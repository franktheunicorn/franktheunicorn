"""
Worker runner — polls each configured forge on an interval and processes PRs.

This is the main loop for the worker service. It:
1. Loads operator and project configs from YAML
2. Builds a ForgeClient per forge entry referenced by configured projects
3. Polls each project against its forge for PRs
4. Scores and stores results
5. Runs the stub review drafter on new/updated PRs
6. Sleeps and repeats
"""

from __future__ import annotations

import argparse
import fcntl
import logging
import os
import re
import shutil
import signal
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING, Any, Literal

import django
import httpx

if TYPE_CHECKING:
    from collections.abc import Sequence

    from franktheunicorn.backends.base import ForgeClient
    from franktheunicorn.config.models import (
        AgentCLIReviewerConfig,
        CodeRabbitConfig,
        LLMBackendConfig,
        OperatorConfig,
        ProjectConfig,
        SnowflakeReviewConfig,
        WatchedUserConfig,
    )
    from franktheunicorn.core.models import PullRequest, ReviewDraft, ReviewRound
    from franktheunicorn.data_access.github.diff_fetcher import DiffFetcher
    from franktheunicorn.review.agent_cli import AgentCLIFinding
    from franktheunicorn.review.coderabbit import CodeRabbitFinding
    from franktheunicorn.review.prior_comments import PriorComment
    from franktheunicorn.review.snowflake_review import SnowflakeFinding
    from franktheunicorn.worker.review_pool import ReviewItem, ReviewPool
    from franktheunicorn.worker.watcher import Watcher

    #: The finding lists the per-tool ``run_review`` callables return. Three
    #: independent dataclasses — no shared base — so the union is the honest
    #: type; ``Any`` hid that the three tools answer in three different shapes.
    #: ``Sequence`` not ``list`` so a tool returning ``list[CodeRabbitFinding]``
    #: is assignable despite list invariance.
    type _ReviewToolFinding = CodeRabbitFinding | AgentCLIFinding | SnowflakeFinding


def _raise_keyboard_interrupt(signum: int, frame: FrameType | None) -> None:
    """Convert SIGTERM into KeyboardInterrupt so the main loop's ``finally``
    cleanup runs (close clients, release worker.lock). Container orchestrators
    send SIGTERM before SIGKILL on shutdown.
    """
    raise KeyboardInterrupt


# Explicit name, not __name__: `python -m franktheunicorn.worker.runner` runs
# this file as __main__, and a "__main__" logger sits outside the
# franktheunicorn hierarchy, inherits the root logger's WARNING level, and
# silently drops every INFO line this module emits — the startup preflight
# verdicts, the per-reviewer outcomes, the cycle summary. Every other entry
# point (manage.py run_worker, imports) already used this name, so both module
# copies now share one logger under the project's INFO level.
logger = logging.getLogger("franktheunicorn.worker.runner")

_VALID_LOG_LEVELS = ("CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG", "NOTSET")

# Sentinel returned by _resolve_cwd_for_tool as temp_branch when running
# remotely over SSH.  Distinguishes "no branch needed" (remote) from "merge
# conflict" (None) so callers don't misidentify remote execution as a conflict.
# The value can never collide with a real git branch name because the only
# branch name franktheunicorn creates is "franktheunicorn-review-{pr.number}".
_REMOTE = "<<remote>>"


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="franktheunicorn-worker",
        description="Run the franktheunicorn background worker.",
    )
    parser.add_argument(
        "--log-level",
        choices=_VALID_LOG_LEVELS,
        default=None,
        help=(
            "Set the log level (default: from operator.yaml's log_level, or INFO). "
            "Overrides both YAML config and the FRANK_LOG_LEVEL env var."
        ),
    )
    parser.add_argument(
        "--debug",
        action="store_const",
        const="DEBUG",
        dest="log_level",
        help="Shortcut for --log-level=DEBUG.",
    )
    return parser.parse_args(argv)


def run_worker(argv: Sequence[str] | None = None) -> None:
    """Main worker entry point.

    ``argv`` is parsed for ``--log-level`` / ``--debug``. Default ``None``
    means "no CLI args" — argparse is *not* allowed to fall back to
    ``sys.argv`` here, since this function is also called from the Django
    ``run_worker`` management command (where ``sys.argv`` contains
    ``manage.py``-specific tokens that this parser would reject). The
    ``__main__`` entry point below is the only caller that forwards
    ``sys.argv[1:]`` explicitly.
    """
    args = _parse_args(list(argv) if argv is not None else [])

    from franktheunicorn.env_loader import load_project_dotenv

    load_project_dotenv()
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "franktheunicorn.settings")
    django.setup()

    from django.conf import settings

    from franktheunicorn.backends import make_client
    from franktheunicorn.backends.mock import MockForgeClient
    from franktheunicorn.config.loader import load_operator_config, load_project_configs
    from franktheunicorn.config.resolver import ensure_github_username, get_forge_entry

    # Precedence: --log-level CLI flag > FRANK_LOG_LEVEL env > operator.yaml > INFO.
    # The env var path is already applied inside the resolver, so reading
    # settings.FRANK_LOG_LEVEL covers env + YAML.
    log_level = args.log_level or getattr(settings, "FRANK_LOG_LEVEL", "INFO")
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )
    logger.debug("Log level set to %s", log_level)

    # Acquire instance lock to prevent duplicate workers.
    data_dir = Path(getattr(settings, "DATA_DIR", Path.home() / ".review-agent"))
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = data_dir / "worker.lock"
    lock_fd = open(lock_path, "w")  # noqa: SIM115
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        logger.error("Another worker instance is already running (lock: %s). Exiting.", lock_path)
        lock_fd.close()
        sys.exit(1)

    # The flock guarantees no other worker holds these rows, so anything
    # still "running" was orphaned by a crash/kill — requeue it (the worker
    # must be safe to kill and restart).
    from franktheunicorn.worker.commands import requeue_interrupted_commands

    try:
        requeue_interrupted_commands()
    except Exception:
        logger.exception("Failed to requeue interrupted worker commands")

    operator_config = load_operator_config(settings.FRANK_OPERATOR_CONFIG)
    # Infer github_username from the token if not explicitly set. We do this
    # here rather than during Django settings load so settings has no live
    # network dependency (manage.py check / migrate / tests stay offline).
    ensure_github_username(operator_config)
    project_configs = load_project_configs(settings.FRANK_PROJECTS_DIR)

    if not project_configs:
        logger.warning("No project configs found in %s", settings.FRANK_PROJECTS_DIR)
        logger.info("The worker will keep running and check again each cycle.")

    # Build one ForgeClient per forge entry referenced by configured
    # projects. Projects sharing a forge share a client. In mock mode a
    # single MockForgeClient serves all projects regardless of their
    # ``forge:`` field.
    clients: dict[str, ForgeClient] = {}
    if settings.FRANK_MOCK_MODE:
        logger.info("Running in MOCK mode — using fixture data")
        mock_client: ForgeClient = MockForgeClient(settings.FRANK_FIXTURES_DIR)
        # Same instance used for every project's forge name.
        for pc in project_configs:
            from franktheunicorn.config.models import ProjectConfig

            if isinstance(pc, ProjectConfig):
                clients[pc.forge] = mock_client
        if not clients:
            clients["github"] = mock_client
    else:
        from franktheunicorn.config.models import ProjectConfig

        forge_names_used = {
            pc.forge for pc in project_configs if isinstance(pc, ProjectConfig) and pc.enabled
        }
        for forge_name in sorted(forge_names_used):
            try:
                entry = get_forge_entry(operator_config, forge_name)
            except KeyError as exc:
                logger.error(
                    "Skipping forge %r: %s. Projects using this forge will not be polled.",
                    forge_name,
                    exc,
                )
                continue
            try:
                clients[forge_name] = make_client(entry)
            except (NotImplementedError, ValueError) as exc:
                logger.error(
                    "Could not build client for forge %r (type=%s): %s",
                    forge_name,
                    entry.type,
                    exc,
                )
                continue
            logger.info(
                "Forge %r ready (type=%s, base_url=%s)",
                forge_name,
                entry.type,
                entry.base_url,
            )
        if not clients and forge_names_used:
            logger.error(
                "No usable forge clients for the configured forge(s) %s. Configure "
                "operator.yaml::forges or set FRANK_MOCK_MODE=true. Exiting.",
                ", ".join(sorted(forge_names_used)),
            )
            sys.exit(1)
        if not clients:
            # No *projects*, so no forge to build a client for — which is not a
            # misconfiguration and must not exit: line 157 above promises the worker
            # keeps running and checks again each cycle, and it exited instead. It
            # still drains dashboard commands, and a project added to the projects
            # directory is picked up by the per-cycle reload.
            logger.warning(
                "No enabled projects, so no forge clients were built. Staying up to serve "
                "dashboard actions; add a project config and the next cycle will pick it "
                "up (a new *forge* still needs a restart)."
            )

    poll_interval = settings.FRANK_POLL_INTERVAL
    logger.info(
        "Worker starting as %s. Poll interval: %ds",
        operator_config.github_username or "(username not set)",
        poll_interval,
    )

    disabled_backends = _check_backends(operator_config)
    from franktheunicorn.review.backends.preflight import record_disabled_at_boot

    record_disabled_at_boot(disabled_backends)
    # Before the triage seed below: that probes the triage candidate list, which
    # includes the routed reasoning tier only while the tier is not disabled.
    _check_model_tiers(operator_config)
    # Seed triage's own backend health so a backend the boot preflight 86'd
    # is skipped by triage too — without this, triage read llm_backends directly
    # and tried a backend _check_backends had already disabled. Probes the
    # override + llm_backends (Ollama included), so a 403 key or a dead Ollama
    # is down for triage from the first cycle, not the 234th failed command.
    from franktheunicorn.security.triage import seed_triage_backend_health

    seed_triage_backend_health(operator_config)
    _check_agent_cli_reviewers(operator_config)
    _check_ssh_configs(operator_config)
    # Who the committers are, once per boot: write access to each project's
    # committer_repos (worker/committers.py), on the forge's committers_token
    # when one is set. A failure keeps the stored list.
    from franktheunicorn.worker.committers import committer_clients, sync_committers_at_boot

    sync_committers_at_boot(
        clients if settings.FRANK_MOCK_MODE else committer_clients(operator_config, clients),
        project_configs,
    )

    signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)
    # Hangup too, so closing the terminal runs the same shutdown, including
    # stopping local agents, which run in their own sessions and so no longer
    # get the hangup themselves. Not under nohup, which ignores it on purpose.
    if signal.getsignal(signal.SIGHUP) is not signal.SIG_IGN:
        signal.signal(signal.SIGHUP, _raise_keyboard_interrupt)

    stop_interactive = threading.Event()
    interactive = threading.Thread(
        target=_interactive_drain_loop,
        args=(operator_config, stop_interactive),
        name="interactive-commands",
        daemon=True,
    )
    interactive.start()
    logger.info(
        "Interactive command thread started: dashboard buttons and imports run within "
        "~%ds instead of waiting out the poll cycle.",
        INTERACTIVE_POLL_SECONDS,
    )

    # The bulk pool: N threads, each in its own checkout lane, draining everything
    # below interactive priority. This is what makes a large import with --verify
    # feasible — a 142-report archive at one thread is days of serial agent time;
    # at N it's a fraction of that, and the poll cycle keeps running on the main
    # thread because the pool is separate. See WorkerPoolConfig for the knobs.
    pool_concurrency = max(1, operator_config.worker_pool.concurrency)
    stop_pool = threading.Event()
    pool_threads: list[threading.Thread] = []
    for i in range(pool_concurrency):
        t = threading.Thread(
            target=_bulk_drain_loop,
            args=(operator_config, stop_pool, i),
            name=f"bulk-commands-{i}",
            daemon=True,
        )
        t.start()
        pool_threads.append(t)
    logger.info(
        "Bulk command pool started: %d thread(s), each in its own checkout lane "
        "(bulk-0..bulk-%d). Large imports drain N-wide instead of one-at-a-time.",
        pool_concurrency,
        pool_concurrency - 1,
    )

    # The agent-CLI reviewers' own threads (worker_pool.agent_concurrency): with
    # them on, the review runners do the LLM side and these do the agents.
    from franktheunicorn.worker.agent_pool import AgentPool

    agent_pool = AgentPool(operator_config)
    agent_pool.start()

    global _watcher
    stop_watcher = threading.Event()
    watcher_thread = _start_watcher(clients, operator_config, stop_watcher)

    try:
        while True:
            # A cycle failure (e.g. transient "database is locked" from the
            # shared SQLite file) must not kill the daemon — log and retry on
            # the next poll. The config re-read is inside the try for the same
            # reason: outside it, one unreadable YAML file saved while the worker
            # ran would take the daemon down at the top of the next cycle.
            try:
                # Held from startup, a project added to the projects directory
                # mid-run was silently filtered out of the mention scan's
                # allow-list until a restart. A new *forge* still needs one — the
                # clients were built above and _run_cycle warns per skipped
                # project. Cached on file mtime, so a stat per file when nothing
                # changed.
                project_configs = load_project_configs(settings.FRANK_PROJECTS_DIR)
                _run_cycle(
                    clients,
                    project_configs,
                    operator_config.github_username,
                    operator_config,
                    disabled_backends,
                )
            except Exception:
                logger.exception("Poll cycle failed; retrying next interval.")
            # Sleep until the next poll, but wake every COMMAND_POLL_INTERVAL
            # to drain any WorkerCommand rows the dashboard queued (manual
            # test runs, force-run agents, security sandbox). This keeps
            # web-triggered actions responsive even when poll_interval is
            # several minutes.
            #
            # Interactive-only since the bulk pool landed: the pool threads
            # handle everything below PRIORITY_INTERACTIVE, so this window only
            # helps the interactive thread when it is busy with a long command
            # and another button press lands. Drain time still counts against
            # the window so a long interactive command can't wedge the next
            # poll behind it.
            from franktheunicorn.security.queue import PRIORITY_INTERACTIVE

            command_poll_interval = 5
            elapsed = 0.0
            while elapsed < poll_interval:
                window_start = time.monotonic()
                _schedule_branch_ci(project_configs)
                _schedule_comment_cleanup(project_configs)
                _drain_worker_commands(
                    operator_config,
                    # Interactive-only: the bulk pool (separate threads) handles
                    # everything below PRIORITY_INTERACTIVE, so this in-cycle window
                    # only helps the interactive thread when it is busy with a long
                    # command and another button press lands. Without this bound the
                    # window would grab a bulk row and wedge the next poll behind it.
                    min_priority=PRIORITY_INTERACTIVE,
                    # The budget is what's LEFT of the window — a fresh full
                    # budget per drain would let the backlog stretch the
                    # window to nearly twice the interval.
                    deadline_seconds=poll_interval - elapsed,
                )
                wait = min(command_poll_interval, poll_interval - elapsed)
                time.sleep(wait)
                elapsed += time.monotonic() - window_start
            logger.info("Next poll cycle...")
    except KeyboardInterrupt:
        logger.info("Worker shutting down.")
    finally:
        # A second signal (Ctrl-C again, or `make down`'s follow-up) would raise
        # in the middle of this cleanup and skip the rest of it, leaving agents
        # running after the worker. The shutdown is already under way.
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, signal.SIG_IGN)
        from franktheunicorn.review.tool_executor import stop_local_children

        # Local agents first, not after the join: they run in their own
        # sessions, so nothing else stops them, and a launcher's SIGKILL can
        # come seconds after its TERM. Stopped, the interactive thread's run
        # ends as "interrupted by worker shutdown" and the join is short.
        try:
            stopped = stop_local_children()
            if stopped:
                logger.info(
                    "Stopped %d local agent run(s) still going at shutdown, so none keeps "
                    "running (and billing) after the worker.",
                    stopped,
                )
        finally:
            # Asked to stop, then given a moment. A *short* command finishes; a
            # long one does not, and cannot — an agent CLI has a 1500s budget and
            # nobody wants Ctrl-C to take 25 minutes. Anything still running is
            # abandoned in `running` and recovered by requeue_interrupted_commands
            # at next startup, which is why that sweep exists.
            stop_interactive.set()
            interactive.join(timeout=INTERACTIVE_SHUTDOWN_SECONDS)
            if interactive.is_alive():
                logger.info(
                    "Interactive command still running at shutdown; leaving it to the "
                    "next worker's stuck-command sweep."
                )
            # The bulk pool gets the same treatment as the interactive thread:
            # signal, join with a short timeout, and leave anything still running
            # to the next worker's stuck-command sweep. Each pool thread holds its
            # own checkout lane (a git worktree); a run abandoned mid-flight leaves
            # the worktree behind, but it is rebuilt on demand by the next pool
            # thread that needs it.
            stop_watcher.set()
            if watcher_thread is not None:
                watcher_thread.join(timeout=BULK_POOL_SHUTDOWN_SECONDS)
            _watcher = None
            agent_pool.stop(timeout=0)
            stop_pool.set()
            for t in pool_threads:
                t.join(timeout=BULK_POOL_SHUTDOWN_SECONDS)
            alive = [t for t in pool_threads if t.is_alive()]
            if alive:
                logger.info(
                    "%d bulk pool thread(s) still running at shutdown; leaving them to "
                    "the next worker's stuck-command sweep.",
                    len(alive),
                )
        # Close each unique client exactly once (mock mode reuses one instance).
        for c in {id(v): v for v in clients.values()}.values():
            try:
                c.close()
            except Exception:
                logger.debug("Error closing forge client", exc_info=True)
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        lock_fd.close()


#: The running watcher (``worker/watcher.py``), when ``watch.interval_seconds`` is
#: on. Module-level because the cycle and the operator scan read it and are
#: called from places that don't carry the worker's state.
_watcher: Watcher | None = None


def _start_watcher(
    clients: Mapping[str, object],
    operator_config: OperatorConfig,
    stop: threading.Event,
) -> threading.Thread | None:
    """Start the watcher thread, or say why there isn't one."""
    global _watcher
    from django.conf import settings

    from franktheunicorn.config.loader import load_project_configs
    from franktheunicorn.worker.watcher import Watcher

    interval = operator_config.watch.interval_seconds
    if interval <= 0:
        logger.info(
            "Watcher off (watch.interval_seconds: 0): new, closed and involved-in PRs are "
            "found by the cycle's poll, its 10-minute open-PR sync and the operator scan."
        )
        return None
    if not clients:
        return None

    def client_for_token(entry: WatchedUserConfig) -> ForgeClient | None:
        from franktheunicorn.backends.github import GitHubClient
        from franktheunicorn.config.resolver import get_forge_entry
        from franktheunicorn.data_access.base import GITHUB_API_BASE

        try:
            forge = get_forge_entry(operator_config, entry.notifications_forge)
        except KeyError:
            return None
        if forge.type != "github":
            return None
        # No shared rate limiter: it tracks the *polling* token's quota from
        # response headers, and this token's headers would overwrite them.
        return GitHubClient(token=entry.token, base_url=forge.base_url or GITHUB_API_BASE)

    _watcher = Watcher(
        clients,
        operator_config,
        load_projects=lambda: load_project_configs(settings.FRANK_PROJECTS_DIR),
        clone_path=lambda pc: _clone_path(pc, None),
        client_for_token=client_for_token,
    )
    thread = threading.Thread(target=_watcher.run, args=(stop,), name="watcher", daemon=True)
    thread.start()
    logger.info(
        "Watcher started: every %ds, new/closed PRs and changes to PRs you are involved in "
        "(watch.interval_seconds).",
        interval,
    )
    return thread


def _mask_key(key: str) -> str:
    """Return a masked version of an API key for safe logging: first 2 + last 2 chars."""
    if len(key) <= 4:
        return "*" * len(key)
    return key[:2] + "…" + key[-2:]


def _seed_token_param_fallback(model: str, base_url: str, token_param: str) -> None:
    """Persist the discovered token param name so OpenAIBackend skips its own first-attempt error."""
    try:
        from franktheunicorn.core.models import LLMBackendFallback

        LLMBackendFallback.objects.update_or_create(
            provider="openai",
            model=model,
            base_url=base_url,
            defaults={"token_param": token_param},
        )
    except Exception:
        logger.debug("Could not seed LLM token-param fallback state to DB.", exc_info=True)


#: Providers this preflight can prove nothing about, because they authenticate
#: somewhere other than an env var frank reads.
#:
#: Derived from each backend class's ``_default_key_env`` rather than listed by
#: hand, which is how the hardcoded ``("stub", "ollama")`` pair came to disable
#: every other keyless provider. ``agent-cli`` was the sharpest case — it is
#: documented as needing no key (auth belongs to the CLI), and the preflight
#: disabled it with "no API key in env var '(unset)'", so an operator copying the
#: example config got zero findings forever and a log telling them to fix a key
#: that does not exist. ``claude-code``, ``llama-cpp``, ``vllm`` and ``rlm`` were
#: all caught by the same trap. The logic now lives in
#: ``review.backends.preflight`` so the boot probe and triage's backend-health
#: seed share one source of truth.
def _provider_needs_api_key(provider: str) -> bool:
    """Delegate to the shared preflight helper (kept for the call sites below)."""
    from franktheunicorn.review.backends.preflight import needs_api_key

    return needs_api_key(provider)


def _check_backends(operator_config: OperatorConfig) -> frozenset[int]:
    """Probe each configured LLM backend and return indices of those that fail.

    Every backend gets exactly one verdict line — OK, DISABLED or SKIPPED — and
    the run ends with a roll-up. The completeness is the point: this used to
    ``continue`` past stub/ollama and log unknown providers at DEBUG, so a config
    where nothing usable was set up produced a startup log that didn't mention
    some backends at all. A backend that is never going to work should say so
    before the first poll rather than silently at the first LLM call, which is
    where "no agent ingestions have happened" comes from.
    """
    import os

    disabled: set[int] = set()
    #: Backends nothing was proven about — no probe exists, or none is needed.
    unchecked: list[str] = []

    if not operator_config.llm_backends:
        # Not an error when triage has its own backend: that config is documented and
        # tested as supported, and the review path being unconfigured is a separate
        # (quieter) fact from "nothing can call a model at all".
        if operator_config.security_triage.llm_backend is not None:
            logger.warning(
                "No llm_backends configured, so PR review, shepherding and llm_checks "
                "have no model. security_triage.llm_backend is set, so triage still "
                "works — add an llm_backends entry if you want the review path too."
            )
        elif agents := [rc.name for rc in resolve_agent_cli_reviewers(operator_config)]:
            logger.warning(
                "No llm_backends configured: the LLM review, and any llm_check without a "
                "model_routing tier, is skipped; the agent-CLI reviewers (%s) still review "
                "PRs. Add an llm_backends entry for the rest.",
                ", ".join(agents),
            )
        else:
            logger.error(
                "No llm_backends configured in operator.yaml. Every agent run will finish "
                "with nothing to show — add a backend and restart the worker."
            )
        return frozenset()

    logger.info("Checking %d configured LLM backend(s) ...", len(operator_config.llm_backends))
    from franktheunicorn.review.backends.preflight import (
        default_key_env,
        probe_llm_backend,
    )

    for idx, bc in enumerate(operator_config.llm_backends):
        provider = bc.provider.lower()
        base_url = bc.base_url or {
            "claude": "https://api.anthropic.com",
            "openai": "https://api.openai.com",
            "gemini": "https://generativelanguage.googleapis.com",
        }.get(provider, "(default)")
        masked = _mask_key(os.environ.get(bc.api_key_env or default_key_env(provider), ""))

        result = probe_llm_backend(bc)
        if not result.probed:
            # stub / llama-cpp / vllm / unknown: no probe exists. Named, not
            # skipped in silence — "stub" especially is why an install can look
            # wired up and quietly produce canned reviews.
            logger.info(
                "Backend[%d] %s (%s): SKIPPED preflight — no probe implemented%s",
                idx,
                provider,
                base_url,
                " — note stub returns canned text, not a real review" if provider == "stub" else "",
            )
            unchecked.append(f"{idx}:{provider}")
            continue
        if not result.ok:
            logger.warning(
                "Backend[%d] %s (%s key=%s): DISABLED — preflight failed: %s",
                idx,
                provider,
                base_url,
                masked,
                result.reason,
            )
            disabled.add(idx)
            continue
        if result.token_param is not None:
            # The openai chat probe discovered the server's token-param name;
            # persist it so OpenAIBackend skips its own first-attempt error.
            _seed_token_param_fallback(bc.model or "gpt-4o", bc.base_url or "", result.token_param)
        logger.info(
            "Backend[%d] %s (%s key=%s): OK",
            idx,
            provider,
            base_url,
            masked,
        )

    total = len(operator_config.llm_backends)
    ok = total - len(disabled) - len(unchecked)
    logger.info(
        "LLM backends: %d OK, %d disabled, %d unchecked, of %d configured%s",
        ok,
        len(disabled),
        len(unchecked),
        total,
        f" (unchecked: {', '.join(unchecked)})" if unchecked else "",
    )
    if ok == 0 and not unchecked:
        # The loud case. Every backend failed its probe, so every agent run this
        # process makes produces nothing, and the only prior evidence was N
        # scattered WARNINGs the operator had to add up themselves.
        logger.error(
            "Every configured LLM backend failed preflight. Agent runs will produce no "
            "findings until one works — fix the keys above and restart the worker."
        )

    _report_triage_backend(operator_config)
    return frozenset(disabled)


def _check_model_tiers(operator_config: OperatorConfig) -> None:
    """Probe each ``model_routing.tiers`` backend once and log the routing table.

    A tier that fails its probe is marked disabled, so every task routed to it
    falls back (to ``standard``, then the call site's default) instead of each
    call failing — the same contract ``_check_backends`` gives llm_backends.
    Tiers sharing a connection + model share one probe.
    """
    from franktheunicorn.config.model_routing import (
        describe_routing,
        mark_tier_disabled,
        reset_disabled_tiers,
        routing_warnings,
    )
    from franktheunicorn.review.backends.preflight import probe_llm_backend

    reset_disabled_tiers()
    for warning in routing_warnings(operator_config):
        logger.warning("%s", warning)

    def identity(bc: LLMBackendConfig) -> tuple[str, str, str, str, str]:
        return (bc.provider, bc.model, bc.base_url, bc.api_key_env, bc.reviewer)

    verdicts: dict[tuple[str, str, str, str, str], tuple[bool, str]] = {}
    for name, bc in sorted(operator_config.model_routing.tiers.items()):
        key = identity(bc)
        if key not in verdicts:
            result = probe_llm_backend(bc)
            # No probe for this provider: nothing proven, nothing disabled.
            verdicts[key] = (result.ok or not result.probed, result.reason or "")
            if result.ok and result.token_param is not None:
                _seed_token_param_fallback(
                    bc.model or "gpt-4o", bc.base_url or "", result.token_param
                )
        ok, reason = verdicts[key]
        if not ok:
            mark_tier_disabled(name)
            logger.warning(
                "Model tier %s (%s/%s): DISABLED — preflight failed: %s. Tasks routed "
                "to it fall back to the standard tier / llm_backends[0].",
                name,
                bc.provider,
                bc.model or "default",
                reason,
            )
    for line in describe_routing(operator_config):
        logger.info("%s", line)


def _report_triage_backend(operator_config: OperatorConfig) -> None:
    """Say at startup which model triages, and whether its key is even present.

    ``security_triage.llm_backend`` is a second, nested place a backend can be
    configured, and this loop only walked ``llm_backends`` — so a missing key or an
    unreachable ``base_url`` on the triage backend surfaced at the first security
    report rather than at startup. That is the case CLAUDE.md's "a configured tool
    that can't run logs at WARNING" rule is about.

    A key check rather than a live probe: this is one nested entry and a real API
    call per worker start for a feature that may see no reports for weeks is not a
    trade worth making. The name and the key are the two things that actually go
    wrong.
    """
    import os

    override = operator_config.security_triage.llm_backend
    if override is None:
        return

    provider = override.provider.lower()
    if not _provider_needs_api_key(provider):
        logger.info(
            "Security triage uses its own backend: %s (%s) — no API key needed.",
            provider,
            override.model or "(default model)",
        )
        return

    key_env = override.api_key_env or {
        "claude": "ANTHROPIC_API_KEY",
        "openai": "OPENAI_API_KEY",
        "gemini": "GOOGLE_API_KEY",
    }.get(provider, "")
    if key_env and os.environ.get(key_env, ""):
        logger.info(
            "Security triage uses its own backend: %s (%s), key from %s.",
            provider,
            override.model or "(default model)",
            key_env,
        )
        return

    logger.warning(
        "security_triage.llm_backend is set to %s but there is no API key in %r, so "
        "triage will fail at the first report. Set it, or remove the override to fall "
        "back to llm_backends[0].",
        provider,
        key_env or "(no env var configured)",
    )


def _agent_cli_available_locally(config: AgentCLIReviewerConfig) -> bool:
    """True when the reviewer's launcher binary is on the local PATH."""
    return shutil.which(config.cli_argv[0]) is not None


def resolve_agent_cli_reviewers(
    operator_config: OperatorConfig | None,
) -> list[AgentCLIReviewerConfig]:
    """Resolve which agent-CLI reviewers should run for this operator.

    Enablement is tri-state. An explicit ``True``/``False`` wins. The default
    ``"auto"`` means "use it iff it or a fallback is installed": in local
    mode we probe ``shutil.which``; in SSH mode we enable optimistically and rely on the
    executor's graceful-skip (a missing remote binary yields ``[]``) rather
    than paying for a per-PR remote probe.

    The result is memoized on the ``OperatorConfig`` (PATH does not change
    between PRs), so the ``shutil.which`` probe runs once — typically at worker
    startup — and every subsequent call reuses the cached list.
    """
    if operator_config is None:
        return []
    cached = operator_config._resolved_agent_cli_reviewers
    if cached is not None:
        return cached
    resolved: list[AgentCLIReviewerConfig] = []
    for rc in operator_config.agent_cli_reviewers:
        if rc.enabled == "auto":
            active = (
                rc.remote.mode == "ssh"
                or _agent_cli_available_locally(rc)
                or any(
                    fallback.remote.mode == "ssh" or _agent_cli_available_locally(fallback)
                    for fallback in _fallbacks(rc, operator_config)
                )
            )
        else:
            active = bool(rc.enabled)
        if active:
            resolved.append(rc)
    operator_config._resolved_agent_cli_reviewers = resolved
    return resolved


def _check_agent_cli_reviewers(operator_config: OperatorConfig) -> None:
    """Give every configured agent-CLI reviewer a verdict at startup.

    One line per reviewer — ENABLED, SKIPPED or a warning — and for the ssh ones
    an actual probe of the remote binary. That last part is the point.
    ``resolve_agent_cli_reviewers`` enables an ``ssh``-mode reviewer
    *optimistically* (it won't pay for a remote probe per PR), which is the right
    call per-PR and terrible at startup: a reviewer whose ``cli_path`` isn't on
    the remote PATH reports as enabled, then yields zero findings on every PR
    forever, with the failure buried inside a per-PR DEBUG line. Probing once
    here costs one SSH round trip and turns "claude_cli never fires" into a
    sentence naming the binary and the host.

    Also primes the memoized cache on ``operator_config`` so per-PR processing
    reuses the PATH probe rather than re-running it.
    """
    from franktheunicorn.config.models import agent_binary_in

    resolved = resolve_agent_cli_reviewers(operator_config)
    resolved_names = {rc.name for rc in resolved}

    if not operator_config.agent_cli_reviewers:
        logger.info("Agent CLI reviewers: (none configured)")
        return

    names = {rc.name for rc in operator_config.agent_cli_reviewers}
    for rc in operator_config.agent_cli_reviewers:
        if unknown := [n for n in rc.fallback if n not in names]:
            logger.warning("Agent CLI %r: fallback names no reviewer: %s", rc.name, unknown)
    if unknown := [
        n for n in operator_config.mergeability_triage.backends if n != "llm" and n not in names
    ]:
        logger.warning("mergeability_triage.backends names no reviewer: %s", unknown)

    for rc in operator_config.agent_cli_reviewers:
        where = "ssh" if rc.remote.mode == "ssh" else "local"
        if rc.name not in resolved_names:
            reason = (
                f"{rc.cli_argv[0]!r} not found on PATH"
                if rc.enabled == "auto"
                else f"enabled={rc.enabled!r}"
            )
            logger.info("Agent CLI %r: SKIPPED (%s) — %s", rc.name, where, reason)
            continue
        logger.info(
            "Agent CLI %r: ENABLED (%s) — %s%s%s",
            rc.name,
            where,
            " ".join(rc.cli_argv),
            f", model {rc.model!r} via {rc.model_flag}" if rc.model else "",
            f", read-only via {' '.join(rc.readonly_args)}" if rc.readonly_args else "",
        )
        binary = agent_binary_in(rc.cli_argv, _READONLY_SEEDED_BINARIES)
        if not binary and not rc.readonly_args:
            # An agent frank ships no flags for, or one behind a launcher it does
            # not recognise. Not an error, and the checkout guard still keeps the
            # PR's own agent config away from it, but what the agent itself may
            # do in that checkout is now the operator's call to make visibly.
            logger.warning(
                "Agent CLI %r: frank has no read-only flags for %s, so it runs with "
                "that CLI's default tools in the checkout of the PR it reviews. Set "
                "readonly_args to its own read-only options to contain it.",
                rc.name,
                " ".join(rc.cli_argv),
            )
        if binary and not rc.readonly_args:
            # The seed's read-only flags were overridden away. Not an error (an
            # operator may want an agent that edits), but a reviewer that can run
            # shell commands in a checkout of a stranger's PR should be a choice
            # someone can see, not an accident of an override.
            logger.warning(
                "Agent CLI %r: %s runs without read-only flags (readonly_args is empty), "
                "so it can edit files and run commands in the checkout of the PR it "
                "reviews. Remove the readonly_args override to restore the defaults.",
                rc.name,
                binary,
            )
        if rc.remote.mode == "ssh":
            _probe_remote_agent_cli(rc)


#: Binaries frank ships read-only flags for; an entry for one of them with empty
#: ``readonly_args`` has had them overridden away, which the startup check names.
_READONLY_SEEDED_BINARIES = frozenset({"claude", "codex", "cortex", "cursor-agent", "pi"})

#: Echoed through the remote command path to prove a command actually ran there.
_REMOTE_PROBE_SENTINEL = "frank-remote-ok"


def _probe_remote_agent_cli(rc: AgentCLIReviewerConfig) -> None:
    """Prove an ssh-mode reviewer can actually run something on the remote.

    Never raises and never disables anything — the reviewer stays enabled either
    way, because a probe that fails for its own reasons (a slow bastion, a wrapper
    wanting a TTY) shouldn't switch off a working reviewer. It only says so.

    Two steps, in this order, because the first is the one nothing else can see.
    """
    from franktheunicorn.review.tool_executor import RemoteSSHExecutor

    binary = rc.cli_argv[0]
    workspace = rc.remote.remote_workspace_dir or "."
    try:
        executor = RemoteSSHExecutor(config=rc.remote)
        # Step one is not "is the binary installed", it is "does a command sent
        # this way run at all". A wrapper that takes no remote-command argument
        # discards ours, opens a shell, exits on EOF, and returns 0 with empty
        # stdout — which every caller downstream reads as "the repo has no diff",
        # i.e. a clean review. Round-tripping a sentinel is the only way to tell
        # those apart, and it goes through the same executor.run() the review
        # uses, so it proves that path rather than a similar-looking one.
        echo = executor.run(["echo", _REMOTE_PROBE_SENTINEL], cwd=workspace, timeout=60)
    except Exception:
        logger.warning(
            "Agent CLI %r: could not probe the remote (see DEBUG); leaving it enabled.",
            rc.name,
            exc_info=True,
        )
        return

    if echo is None:
        logger.warning(
            "Agent CLI %r: the remote probe never came back — `%s` failed or timed out "
            "from this host. Reviews will produce nothing until it works.",
            rc.name,
            " ".join(rc.remote.ssh_command),
        )
        return
    if _REMOTE_PROBE_SENTINEL not in (echo.stdout or ""):
        logger.warning(
            "Agent CLI %r: `%s` returned exit %d but did not run our command "
            "(stdout %r, stderr %r). Reviews will silently produce nothing, because an "
            "unrun `git diff` is indistinguishable from a repo with no changes. Check how "
            "that command takes a remote command to run.",
            rc.name,
            " ".join(rc.remote.ssh_command),
            echo.returncode,
            (echo.stdout or "")[:200],
            (echo.stderr or "")[:200],
        )
        return

    # Does the workspace actually exist there? The review's failure message used to
    # tell the operator to go and check this by hand, which is a thing we can just
    # do once, here, where a single line answers it for every PR afterwards.
    listed = executor.run(["ls", "-d", workspace], cwd=".", timeout=60)
    if listed is None or not listed.ok:
        logger.warning(
            "Agent CLI %r: remote_workspace_dir %s does not exist on the remote (or is "
            "not readable): %s. prepare_repo will try to create it per project; if that "
            "fails every review returns nothing.",
            rc.name,
            workspace,
            "no result" if listed is None else (listed.stderr or "").strip()[:200],
        )
    else:
        logger.info("Agent CLI %r: remote workspace %s exists", rc.name, workspace)

    # Only now is "is the CLI installed" a meaningful question — and it is asked
    # through the same invocation shape as the review. An earlier version wrapped
    # this in `sh -lc`, which the real call never gets, so the probe could pass on
    # a login-shell PATH while every review failed with command-not-found.
    found = executor.run(["command", "-v", binary], cwd=workspace, timeout=60)
    if found is None or not found.ok or not found.stdout.strip():
        detail = "no result" if found is None else (found.stderr or found.stdout or "").strip()
        logger.warning(
            "Agent CLI %r: %r is not on the remote PATH for a non-interactive session (%s). "
            "Every review will come back empty. Set cli_path to an absolute path, or make the "
            "binary visible from the shell `%s` starts.",
            rc.name,
            binary,
            detail[:200] or "no output",
            " ".join(rc.remote.ssh_command),
        )
        return
    logger.info("Agent CLI %r: remote %r found at %s", rc.name, binary, found.stdout.strip()[:200])


def _check_ssh_configs(operator_config: OperatorConfig) -> frozenset[str]:
    """Probe SSH connectivity for each enabled tool that uses remote SSH execution.

    Logs results at INFO (reachable) or WARNING (unreachable) so operators see
    SSH problems at startup rather than buried in per-PR retry logs.
    Returns the names of tools whose SSH probe failed.
    """
    from franktheunicorn.review.tool_executor import RemoteSSHExecutor

    failed: set[str] = set()

    tool_remotes: list[
        tuple[str, CodeRabbitConfig | SnowflakeReviewConfig | AgentCLIReviewerConfig]
    ] = [
        ("coderabbit", operator_config.coderabbit),
        ("snowflake_review", operator_config.snowflake_review),
    ]
    # Enabled agent-CLI reviewers configured for SSH execution get a probe too.
    for rc in resolve_agent_cli_reviewers(operator_config):
        tool_remotes.append((f"agent:{rc.name}", rc))

    for tool_name, tool_config in tool_remotes:
        # Agent reviewers are already filtered to "enabled"; the purpose-built
        # tools carry a plain bool ``enabled`` flag to honor here.
        if getattr(tool_config, "enabled", True) is False:
            continue
        remote = tool_config.remote
        if remote.mode != "ssh":
            continue

        executor = RemoteSSHExecutor(config=remote)
        ssh_display = " ".join(remote.ssh_command)
        target = executor._ssh_target()
        target_hint = f" (target={target!r})" if target else " (no host — wrapper handles routing)"

        if executor._probe_ssh():
            logger.info("SSH[%s] %s%s: OK", tool_name, ssh_display, target_hint)
        else:
            logger.warning(
                "SSH[%s] %s%s: preflight probe failed"
                " — SSH may be misconfigured; remote git operations will retry but are"
                " unlikely to succeed until connectivity is restored",
                tool_name,
                ssh_display,
                target_hint,
            )
            failed.add(tool_name)

    return frozenset(failed)


_HEALTH_STALE_DAYS = 7


def _maybe_refresh_repo_health(
    pc: object,
    repo_path: Path | None,
) -> None:
    """Run repo health analysis if the snapshot is missing or stale (>7 days)."""
    if repo_path is None:
        return
    try:
        from datetime import timedelta

        from django.utils import timezone

        from franktheunicorn.config.models import ProjectConfig
        from franktheunicorn.core.models import Project
        from franktheunicorn.worker.repo_health import analyze_repo_health, snapshot_to_dict

        if not isinstance(pc, ProjectConfig):
            return

        project = Project.objects.filter(owner=pc.owner, repo=pc.repo).first()
        if project is None:
            return

        cutoff = timezone.now() - timedelta(days=_HEALTH_STALE_DAYS)
        if project.repo_health_analyzed_at and project.repo_health_analyzed_at >= cutoff:
            return

        logger.info("Running repo health analysis for %s/%s ...", pc.owner, pc.repo)
        snapshot = analyze_repo_health(repo_path)
        project.repo_health_snapshot = snapshot_to_dict(snapshot)
        project.repo_health_analyzed_at = timezone.now()
        project.save(update_fields=["repo_health_snapshot", "repo_health_analyzed_at"])
        logger.info(
            "Repo health analysis complete for %s/%s: %d churn files, %d contributors",
            pc.owner,
            pc.repo,
            len(snapshot.high_churn_files),
            len(snapshot.contributors),
        )
    except Exception:
        logger.debug(
            "Repo health analysis failed for %s/%s",
            getattr(pc, "owner", "?"),
            getattr(pc, "repo", "?"),
            exc_info=True,
        )


def _build_repo_health_context(pr: object) -> str:
    """Format repo health context for a PR's changed files."""
    try:
        from franktheunicorn.worker.repo_health import format_health_for_review, snapshot_from_dict

        snapshot_data = pr.project.repo_health_snapshot  # type: ignore[attr-defined]
        if not snapshot_data:
            return ""
        snapshot = snapshot_from_dict(snapshot_data)
        changed_files: list[str] = pr.changed_files or []  # type: ignore[attr-defined]
        return format_health_for_review(snapshot, changed_files)
    except Exception:
        return ""


def _should_auto_review(pr: PullRequest, operator_username: str) -> bool:
    """Shared review-gating predicate for the ``mentioned_or_authored`` policy.

    Returns True when the operator authored the PR, is a requested reviewer,
    is an assignee, or is @-mentioned in the PR body — i.e. the operator is
    personally involved. Reuses the same ``is_operator_involved`` predicate
    that drives the "Mentioned" dashboard queue, so gating and routing never
    disagree.

    An empty ``operator_username`` returns True: with no operator identity we
    cannot tell who is involved, so we fall back to reviewing everything
    (pre-gating behavior — safe default).
    """
    from franktheunicorn.scoring.signals import is_operator_involved

    if not operator_username:
        return True
    if pr.author and pr.author.lower() == operator_username.lower():
        return True
    return is_operator_involved(
        body=pr.body or "",
        assignees=list(pr.assignees or []),
        requested_reviewers=list(pr.requested_reviewers or []),
        operator_username=operator_username,
    )


@dataclass(frozen=True)
class ReviewSkip:
    """Why the review pipeline declined to run on a PR.

    A short machine-ish ``reason`` for counting, and a sentence saying what to
    change. The second half is the point: "no agent ingestions have happened" is
    almost never a broken pipeline, it's one of four gates doing exactly what it
    was configured to do, and nothing said which or how to turn it off.
    """

    reason: str
    explanation: str


#: Source key for the built-in LLM drafter, which has no config entry of its own.
LLM_REVIEW_SOURCE = "llm"


#: Which reviewers a pass over a PR is for. ``all`` is every configured
#: reviewer; ``llm`` everything but the agent-CLI reviewers (the review runners'
#: share when the agent threads are on); ``agents`` only the agent-CLI reviewers.
ReviewScope = Literal["all", "llm", "agents"]


def agent_threads_enabled(operator_config: OperatorConfig | None) -> bool:
    """Whether the agent-CLI reviewers run on their own threads (``agent_concurrency``)."""
    if operator_config is None:
        return False
    threads = getattr(operator_config.worker_pool, "agent_concurrency", 0)
    return isinstance(threads, int) and threads > 0


def default_review_scope(operator_config: OperatorConfig | None) -> ReviewScope:
    """The review runners' scope: everything, or all but the agents when they have threads."""
    return "llm" if agent_threads_enabled(operator_config) else "all"


def agent_review_sources(operator_config: OperatorConfig | None) -> set[str]:
    """The agent-CLI reviewers that are owed turns, by source key."""
    if operator_config is None:
        return set()
    names = {rc.name for rc in resolve_agent_cli_reviewers(operator_config)}
    return expected_review_sources(operator_config) & names


def _scoped_sources(operator_config: OperatorConfig | None, scope: ReviewScope) -> set[str]:
    expected = expected_review_sources(operator_config)
    if scope == "all":
        return expected
    agents = agent_review_sources(operator_config)
    return agents if scope == "agents" else expected - agents


def llm_run_key(provider_source: str) -> str:
    """Where one provider's turn in the LLM pipeline is recorded in agent_runs."""
    return f"{LLM_REVIEW_SOURCE}:{provider_source}"


def stub_only(operator_config: OperatorConfig | None) -> bool:
    """No usable llm_backends outside mock_mode: the LLM side would be StubBackend's canned text."""
    return (
        operator_config is not None
        and not operator_config.llm_backends
        and not operator_config.mock_mode
    )


def expected_review_sources(operator_config: OperatorConfig | None) -> set[str]:
    """Every reviewer that should get a turn on a PR, by source key.

    The set the rescan compares against. Built from config rather than from what
    happens to be on the PR, so enabling a new reviewer makes every already-seen
    PR eligible for it instead of only the ones opened afterwards.
    """
    if operator_config is None:
        return {LLM_REVIEW_SOURCE}
    sources = set() if stub_only(operator_config) else {LLM_REVIEW_SOURCE}
    from franktheunicorn.review.agent_cli import usage_paused

    # A paused reviewer with no free fallback isn't owed a turn yet; leaving it out
    # keeps the backfill from re-preparing every PR each cycle just to skip it.
    sources |= {
        rc.name
        for rc in resolve_agent_cli_reviewers(operator_config)
        if not all(usage_paused(c) for c in [rc, *_fallbacks(rc, operator_config)])
    }
    if operator_config.coderabbit.enabled:
        sources.add("coderabbit")
    if operator_config.snowflake_review.enabled:
        sources.add("snowflake")
    return sources


def _fallbacks(
    reviewer: AgentCLIReviewerConfig, operator_config: OperatorConfig
) -> list[AgentCLIReviewerConfig]:
    by_name = {rc.name: rc for rc in operator_config.agent_cli_reviewers}
    return [
        rc
        for rc in (by_name[n] for n in reviewer.fallback if n in by_name)
        # enabled: auto means "if installed", for a fallback as for anything else.
        if rc.enabled != "auto" or rc.remote.mode == "ssh" or _agent_cli_available_locally(rc)
    ]


def _take_agent_cli_turn(
    pr: PullRequest,
    reviewer: AgentCLIReviewerConfig,
    operator_config: OperatorConfig | None,
    *,
    force: bool,
    run: Callable[[AgentCLIReviewerConfig], str],
    ran: dict[str, str],
    log: Callable[[str], None],
) -> str:
    """Run *reviewer*, or its first usable fallback when it cannot review.

    *ran* is this PR's runs so far: three paused cursor entries naming coco cost one
    coco run, and the rest are recorded as covered by it so they aren't owed again.
    """
    from franktheunicorn.review.agent_cli import usage_paused

    if reviewer.name in ran:
        return f"already ran on this PR ({ran[reviewer.name]})"
    unavailable = False
    if force or not usage_paused(reviewer):
        log(f"Running {reviewer.name} agent CLI review...")
        ran[reviewer.name] = run(reviewer)
        info = (pr.agent_runs or {}).get(reviewer.name, {})
        unavailable = isinstance(info, dict) and info.get("status") in {"failed", "no-checkout"}
        if not usage_paused(reviewer) and not unavailable:
            return ran[reviewer.name]
    reason = "unavailable" if unavailable else "paused on a usage limit"
    for fallback in _fallbacks(reviewer, operator_config) if operator_config else []:
        if usage_paused(fallback):
            continue
        # A fallback that already reviewed this head isn't run again: drafts would double.
        if fallback.name not in ran and not _reviewed_this_head(pr, fallback.name):
            log(f"{reviewer.name} is {reason}; running {fallback.name}...")
            ran[fallback.name] = run(fallback)
        if not _reviewed_this_head(pr, fallback.name):
            continue
        record_agent_run(pr, reviewer.name, status=f"fallback:{fallback.name}")
        state = "unavailable" if unavailable else "paused"
        return f"{state}; {fallback.name} took its turn ({ran.get(fallback.name, 'earlier')})"
    if unavailable:
        return f"unavailable: {ran[reviewer.name]}; no fallback reviewed it"
    return "paused: its CLI hit a usage limit and no fallback reviewed it"


def _reviewed_this_head(pr: PullRequest, source: str) -> bool:
    info = (pr.agent_runs or {}).get(source)
    return (
        isinstance(info, dict)
        and info.get("status") == "ok"
        and _run_matches_head(info, pr.head_sha or "", re_review=True)
    )


def record_agent_run(
    pr: PullRequest,
    source: str,
    *,
    status: str,
    findings: int = 0,
    candidates: int | None = None,
    extra: dict[str, object] | None = None,
) -> None:
    """Note that *source* had a turn on *pr*, whatever came of it.

    ``candidates`` is a candidate-first check's count of problems it
    considered (review/checks/candidates.py); stored only when given, so
    ``findings: 0, candidates: 0`` reads as "never engaged" and ``findings: 0,
    candidates: 4`` as "looked and ruled each out".

    Never raises: losing this bookkeeping is worth a log line, not a failed
    review. Written with a targeted ``update`` on the JSON column so it can't
    clobber whatever else the poll cycle has changed on the row.
    """
    from django.db import transaction
    from django.utils import timezone

    from franktheunicorn.core.models import PullRequest as PullRequestModel

    try:
        # Re-read immediately before the merge rather than trusting the dict
        # loaded with ``pr`` at the top of process_pr: the diff fetch, the LLM
        # calls and the agent-CLI runs all happen in between, and the poll
        # cycle marks runs stale in that window. Merging onto the stale copy
        # wrote those flags back off, so a push stopped re-reviewing the other
        # sources — the inverse of the clobber this update style prevents, and
        # the expensive direction.
        with transaction.atomic():
            stored = (
                PullRequestModel.objects.filter(pk=pr.pk)
                .values_list("agent_runs", flat=True)
                .first()
            )
            runs = dict(stored or {})
            entry: dict[str, object] = {
                "at": timezone.now().isoformat(),
                "status": status,
                "findings": findings,
                "head_sha": pr.head_sha or "",
            }
            if candidates is not None:
                entry["candidates"] = candidates
            if extra:
                entry.update(extra)
            runs[source] = entry
            PullRequestModel.objects.filter(pk=pr.pk).update(agent_runs=runs)
        pr.agent_runs = runs
    except Exception:
        logger.debug("Could not record the %s run for PR #%d", source, pr.number, exc_info=True)


def forget_agent_runs(pr: PullRequest, sources: Collection[str]) -> list[str]:
    """Drop *sources*' run records from *pr*, so those reviewers are owed again.

    How Force Run Agents hands the agent-CLI reviewers to the agent threads
    when they have their own (``worker_pool.agent_concurrency``): the button
    runs the LLM side at once and leaves these owed, and the next free agent
    thread takes them. Returns the sources that had a record. Same targeted
    update as :func:`record_agent_run`, so nothing else on the row is touched.
    """
    from django.db import transaction

    from franktheunicorn.core.models import PullRequest as PullRequestModel

    wanted = set(sources)
    if not wanted:
        return []
    with transaction.atomic():
        stored = (
            PullRequestModel.objects.filter(pk=pr.pk).values_list("agent_runs", flat=True).first()
        )
        runs = dict(stored or {})
        dropped = sorted(name for name in wanted if name in runs)
        for name in dropped:
            del runs[name]
        if dropped:
            PullRequestModel.objects.filter(pk=pr.pk).update(agent_runs=runs)
    pr.agent_runs = runs
    return dropped


def _run_matches_head(info: object, head_sha: str, *, re_review: bool) -> bool:
    """Whether this recorded run still covers the PR's current head.

    A run with no ``head_sha`` and no ``stale`` flag predates push tracking.
    It counts as current so deploying this does not re-review every open PR.
    A push sets ``stale`` or leaves a recorded sha behind the new head; that
    run counts only when *re_review* is false (the PR has been quiet longer
    than ``review_activity_days``).
    """
    if not isinstance(info, dict):
        return False
    stale = bool(info.get("stale"))
    recorded = str(info.get("head_sha") or "")
    moved = stale or (bool(recorded) and bool(head_sha) and recorded != head_sha)
    return not (moved and re_review)


def missing_review_sources(
    pr: PullRequest,
    operator_config: OperatorConfig | None,
    *,
    review_activity_days: int = 30,
    scope: ReviewScope | None = None,
) -> set[str]:
    """Reviewers that still need a turn on *pr*'s current head.

    A PR carrying drafts but no ``agent_runs`` at all predates this bookkeeping,
    and is treated as fully reviewed. That exemption is deliberate and it is about
    money: without it, deploying this would re-review every open PR in the
    database once, at LLM cost, to discover something the operator already knows.
    A rebase-needed draft (``backend_used="auto-conflict"``) does not count: it
    is filed without any reviewer having run, so a PR carrying only that draft
    still owes a real review — otherwise a conflicted PR would read as reviewed
    and never get one even after the rebase un-conflicted it.

    A push invalidates a run that recorded a different ``head_sha``. That
    re-review only happens when the PR moved within ``review_activity_days``.

    *scope* narrows the answer to one side's reviewers (``ReviewScope``); the
    default is :func:`default_review_scope`, the review runners' share.
    """
    from franktheunicorn.backends.poller import activity_is_recent

    runs = pr.agent_runs or {}
    if not runs and pr.review_drafts.exclude(backend_used="auto-conflict").exists():
        return set()
    re_review = activity_is_recent(pr.github_updated_at, review_activity_days)
    satisfied = {
        name
        for name, info in runs.items()
        if _run_matches_head(info, pr.head_sha or "", re_review=re_review)
    }
    wanted = _scoped_sources(operator_config, scope or default_review_scope(operator_config))
    return wanted - satisfied


def settling_window_remaining(pr: PullRequest, pc: ProjectConfig) -> str:
    """Why *pr* is inside its post-push quiet window, or "" to review now.

    ``head_seen_at`` is stamped when the poller first saw the current head
    (row created or push seen). A review owed on a fresh head waits out a
    quiet window so a burst of pushes costs one re-review, not one per push:
    a PR we have never reviewed settles in ``fresh_pr_quiet_minutes`` (a
    brand-new PR usually gets a follow-up push within minutes), a PR we have
    reviewed before settles in ``rereview_quiet_minutes``. 0 disables the
    window. The window only delays — the review runs on the next cycle after
    it lapses — and NULL ``head_seen_at`` (not refreshed since tracking
    existed) means no window at all.
    """
    from datetime import timedelta

    from django.utils import timezone

    seen = pr.head_seen_at
    if seen is None:
        return ""
    if timezone.is_naive(seen):
        from datetime import UTC

        seen = timezone.make_aware(seen, UTC)
    reviewed_before = bool(pr.agent_runs) or pr.review_drafts.exists()
    minutes = pc.rereview_quiet_minutes if reviewed_before else pc.fresh_pr_quiet_minutes
    if minutes <= 0:
        return ""
    age = timezone.now() - seen
    if age >= timedelta(minutes=minutes):
        return ""
    remaining = timedelta(minutes=minutes) - age
    remaining_min = max(1, int(remaining.total_seconds() // 60))
    which = "re-review" if reviewed_before else "first review"
    return (
        f"Its head is only {int(age.total_seconds() // 60)} minute(s) old; the "
        f"{which} waits out the {minutes}-minute quiet window (about {remaining_min} "
        f"more) so a burst of pushes costs one review, not one per push. "
        f"Set fresh_pr_quiet_minutes / rereview_quiet_minutes to 0 to disable."
    )


def review_skip_reason(
    pr: PullRequest,
    pc: ProjectConfig,
    operator_config: OperatorConfig | None,
    *,
    force: bool,
    scope: ReviewScope | None = None,
) -> ReviewSkip | None:
    """The gate that stops a review of *pr*, or None to run the pipeline.

    Split out of ``process_pr`` so the decision has one home and the cycle can
    aggregate it. It used to be four inline early-returns, two of which said
    nothing at all: the drafts-already-exist case — by far the most common —
    returned an empty list silently, and the wip case logged at DEBUG. So a cycle
    that reviewed nothing looked exactly like a cycle that never ran.
    """
    from franktheunicorn.core.models import PullRequest as PullRequestModel

    # Force bypasses review policy, never the requirement for an open PR.
    if (
        pr.state != "open"
        or pr.merged_at is not None
        or (
            pr.pk
            and not PullRequestModel.objects.filter(
                pk=pr.pk, state="open", merged_at__isnull=True
            ).exists()
        )
    ):
        return ReviewSkip("closed", "It was closed or merged upstream.")
    if force:
        return None
    missing = missing_review_sources(
        pr,
        operator_config,
        review_activity_days=getattr(pc, "review_activity_days", 30),
        scope=scope,
    )
    if not missing and pr.review_drafts.exists():
        return ReviewSkip(
            "already-reviewed",
            "Every configured reviewer has had a turn; use Force Run Agents to redo it.",
        )
    if not missing and pr.agent_runs:
        # Ran, found nothing, and left no drafts to prove it. Before agent_runs
        # existed this was indistinguishable from never having run, so the backfill
        # picked it up again every single cycle — a clean PR was re-reviewed
        # forever at full LLM cost.
        return ReviewSkip(
            "reviewed-clean",
            "Every configured reviewer has had a turn and none found anything.",
        )
    settling = settling_window_remaining(pr, pc)
    if settling:
        return ReviewSkip("settling", settling)
    if pr.queue == "wip":
        return ReviewSkip(
            "wip",
            "It is routed to the wip queue (draft, or a WIP title). "
            "Reviews wait until it comes out of draft.",
        )
    policy = getattr(pc, "auto_review_policy", "mentioned_or_authored")
    if policy == "none":
        return ReviewSkip(
            "policy-none",
            f"auto_review_policy is 'none' for {getattr(pc, 'full_name', '?')} — "
            f"it is ingested and scored but never auto-reviewed. "
            f"Set auto_review_policy: all (or mentioned_or_authored) to change that.",
        )
    operator_username = operator_config.github_username if operator_config else ""
    if policy == "triage":
        from franktheunicorn.review.mergeability import current_triage, interest_reason

        triage = current_triage(pr)
        if (
            triage is not None
            and not triage.wants_full_review
            and not interest_reason(pr, pc, operator_username)
        ):
            return ReviewSkip(
                "triage-not-mergeable",
                f"Mergeability triage ({triage.source}) said {triage.verdict}: {triage.summary}",
            )
    if policy == "mentioned_or_authored" and not _should_auto_review(pr, operator_username):
        from franktheunicorn.scoring.areas import earning_review, match_pr_areas

        # An area of interest earns the review only where its entry says so
        # (auto_review: true): this policy exists to bound spend, and a broad
        # area would otherwise widen it without anyone having asked.
        if not earning_review(match_pr_areas(pr, pc)):
            return ReviewSkip(
                "not-involved",
                f"auto_review_policy is 'mentioned_or_authored' and "
                f"{operator_username or '(you)'} is not the author, a requested reviewer, "
                f"an assignee, or @-mentioned, and it matches no review_areas_of_interest "
                f"entry that sets auto_review: true. "
                f"Set auto_review_policy: all to review every PR.",
            )
    # policy == "all" falls through to the full pipeline.
    return None


#: Pause before re-reading a PR's state after a dropped connection.
_STATE_RETRY_SECONDS = 2.0


def refresh_review_state(
    pr: PullRequest, pc: ProjectConfig, forge_client: ForgeClient | None
) -> ReviewSkip | None:
    """Require a fresh, explicitly open forge response before normal reviews.

    Failed reads and incomplete responses leave the stored state alone and
    defer the review. Zombie assessments use their own closed-PR path.
    """
    if forge_client is None:
        return ReviewSkip("state-unavailable", "No forge client can confirm that the PR is open.")
    data: object = None
    for attempt in range(2):
        try:
            data = forge_client.get_pull_request(pc.owner, pc.repo, pr.number)
            break
        except httpx.TransportError as exc:
            # A dropped connection ("Server disconnected without sending a
            # response") is the forge's hiccup, not an answer; one retry keeps
            # it from costing the PR its review until the next pass.
            if attempt == 0:
                time.sleep(_STATE_RETRY_SECONDS)
                continue
            return ReviewSkip("state-unavailable", f"Could not confirm upstream PR state: {exc}")
        except Exception as exc:
            return ReviewSkip("state-unavailable", f"Could not confirm upstream PR state: {exc}")
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("state"), str)
        or data["state"] not in {"open", "closed", "merged"}
    ):
        return ReviewSkip(
            "state-unavailable", "The forge response did not include a known PR state."
        )
    if data["state"] == "open" and data.get("merged") is not True and not data.get("merged_at"):
        return None

    from django.utils import timezone
    from django.utils.dateparse import parse_datetime

    from franktheunicorn.core.models import PullRequest as PullRequestModel

    pr.state = "closed"
    fields = {"state": "closed", "updated_at": timezone.now()}
    merged_at = data.get("merged_at")
    try:
        parsed = parse_datetime(merged_at) if isinstance(merged_at, str) else None
    except ValueError:
        parsed = None
    if parsed is not None:
        if timezone.is_naive(parsed):
            parsed = timezone.make_aware(parsed)
        pr.merged_at = parsed
        fields["merged_at"] = parsed
    PullRequestModel.objects.filter(pk=pr.pk).update(**fields)
    return ReviewSkip("closed", "The forge confirms that the PR is closed or merged.")


def process_pr(
    pr: PullRequest,
    pc: ProjectConfig,
    operator_config: OperatorConfig | None,
    disabled_backends: frozenset[int] = frozenset(),
    diff_http: httpx.Client | None = None,
    repo_path: Path | None = None,
    *,
    forge_client: ForgeClient | None = None,
    force: bool = False,
    log_lines: list[str] | None = None,
    decisions: Counter[str] | None = None,
    scope: ReviewScope | None = None,
) -> list[ReviewDraft]:
    """Run the full review pipeline for a single PR.

    This is the canonical per-PR processing path shared by the worker poll
    loop, the backfill pass, and the dashboard "Force Run Agents" button.

    ``force=True`` runs the full pipeline even when review drafts already
    exist (used by the dashboard to re-run on demand).

    ``decisions`` is bumped with ``"ran"`` or the skip reason, so the caller can
    print one aggregate line per cycle instead of this logging 900 of them.

    *scope* (``ReviewScope``) says which reviewers this pass is for; the
    default is :func:`default_review_scope`. ``agents`` runs only the agent-CLI
    reviewers — the agent threads' pass — and ``llm`` everything but them.

    Returns the list of ReviewDraft objects created by ``draft_review``.
    """
    import contextlib

    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.config.model_routing import routed_backend
    from franktheunicorn.review.drafter import draft_review, ensure_conflict_draft

    if operator_config is None:
        with contextlib.suppress(Exception):
            operator_config = get_operator_config()

    close_http = False
    close_forge = False
    if diff_http is None:
        diff_http = _shared_http_client(operator_config)
        close_http = True

    cr_config: CodeRabbitConfig | None = None
    if operator_config is not None and operator_config.coderabbit.enabled:
        cr_config = operator_config.coderabbit

    if scope is None:
        scope = default_review_scope(operator_config)
    run_llm_side = scope != "agents"
    agent_cli_reviewers = resolve_agent_cli_reviewers(operator_config) if scope != "llm" else []

    snowflake_config: SnowflakeReviewConfig | None = None
    if operator_config is not None and operator_config.snowflake_review.enabled:
        snowflake_config = operator_config.snowflake_review

    def _log(msg: str) -> None:
        logger.info(msg)
        if log_lines is not None:
            log_lines.append(msg)

    live_skip: ReviewSkip | None = None
    review_round: ReviewRound | None = None

    def _close_round() -> None:
        """Number this pass's findings and hold what the round may not add.

        Idempotent, so it runs both before the post-review rescoring (which
        should not count a held finding) and on every way out of the run.
        """
        if review_round is None:
            return
        try:
            from franktheunicorn.review.rounds import apply_round_policy

            outcome = apply_round_policy(pr, pc)
            if outcome.held:
                _log(f"Round {review_round.number}: {outcome.describe()}")
        except Exception:
            logger.exception("Round policy failed for PR #%d", pr.number)

    def _still_open() -> bool:
        """Recheck before each reviewer, including any fallback invocation."""
        nonlocal live_skip
        live_skip = refresh_review_state(pr, pc, forge_client)
        if live_skip is None:
            return True
        if decisions is not None:
            decisions[live_skip.reason] += 1
        _log(f"PR #{pr.number}: review skipped — {live_skip.explanation}")
        return False

    try:
        skip = review_skip_reason(pr, pc, operator_config, force=force, scope=scope)
        if skip:
            # Counted, then logged at DEBUG. Per-PR at INFO would be 900 lines a
            # cycle on a repo the size of Spark; the aggregate the caller prints
            # from this counter is the line that actually answers "did any agent
            # run, and if not, which gate stopped them".
            if decisions is not None:
                decisions[skip.reason] += 1
            # The dashboard must see why even a forced review was declined.
            if force:
                _log(f"PR #{pr.number}: review skipped — {skip.explanation}")
            else:
                logger.debug(
                    "PR #%d: no agent run — %s. %s", pr.number, skip.reason, skip.explanation
                )
            return []

        if forge_client is None and operator_config is not None:
            from franktheunicorn.worker.commands import _forge_client_for

            forge_client = _forge_client_for(pc, operator_config)
            close_forge = forge_client is not None
        if not _still_open():
            return []

        # Deterministic pre-gate: a PR GitHub reports as conflicted cannot be
        # merged, and a full review on top of a conflict is mostly waste — every
        # backend, check and agent CLI runs at full cost and the answer changes
        # completely after the rebase. File the rebase-needed draft and stop.
        # ``mergeable is None`` means GitHub has not computed it yet, not
        # "conflicted" — those PRs still run. ``force`` bypasses: the dashboard's
        # Force Run Agents means redo the lot. The stored verdict refreshes on the
        # next poll that sees the PR move (or the poll_refresh_hours timer catches
        # a base-branch-advance conflict), so a rebased PR is picked up then.
        if pr.mergeable is False and not force:
            ensure_conflict_draft(pr)
            if decisions is not None:
                decisions["conflicted"] += 1
            logger.debug(
                "PR #%d: no agent run — conflicted. Filed the rebase-needed draft; "
                "the full review waits for the rebase.",
                pr.number,
            )
            return []

        if decisions is not None:
            decisions["ran"] += 1
        which = " (agent-CLI reviewers only)" if scope == "agents" else ""
        _log(f"Starting agent run{which} for PR #{pr.number}: {pr.title}")

        # Fetch the PR's real unified diff for the LLM pipeline. Without it,
        # draft_review falls back to a filename-only placeholder and the
        # backends never see the actual changes. Failure degrades gracefully
        # to that placeholder.
        #
        # Prefer the project's own ForgeClient: it targets the *configured*
        # forge (GitHub, GHE, GitLab, Gitea) with the right auth, so we get a
        # real diff on every forge and never accidentally read a same-named
        # public-GitHub repo. Only when no client is supplied (direct/legacy
        # callers) do we fall back to the public-GitHub dual-path DiffFetcher.
        pr_diff = ""
        try:
            if forge_client is not None:
                _log("Fetching PR diff via forge client...")
                pr_diff = forge_client.get_pull_request_diff(pc.owner, pc.repo, pr.number)
            else:
                from franktheunicorn.data_access.github.diff_fetcher import DiffFetcher

                _log("Fetching PR diff...")
                pr_diff = DiffFetcher(client=diff_http).fetch(pc.owner, pc.repo, pr.number).raw_diff
        except Exception:
            logger.debug(
                "Diff fetch failed for PR #%d; using changed-files placeholder.",
                pr.number,
                exc_info=True,
            )

        effective_config = operator_config
        if disabled_backends and operator_config is not None:
            active = [
                bc
                for i, bc in enumerate(operator_config.llm_backends)
                if i not in disabled_backends
            ]
            effective_config = operator_config.model_copy(update={"llm_backends": active})

        # Before the external context: a PR the triage turns away needs only the diff.
        if getattr(pc, "auto_review_policy", "") == "triage" and effective_config is not None:
            from franktheunicorn.review.mergeability import (
                current_triage,
                interest_reason,
                record_triage,
                run_triage,
            )

            triage = current_triage(pr)
            # No diff, no triage: an empty-diff "unclear" would stick to this head.
            if triage is None and pr_diff:
                if not _still_open():
                    return []
                triage = run_triage(pr, pc, effective_config, pr_diff)
                if triage is not None:
                    record_triage(pr, triage)
                    line = (
                        f"Mergeability triage ({triage.source}): {triage.verdict}: {triage.summary}"
                    )
                    # INFO only for the ones that go on: the rest are most PRs, every push.
                    if triage.wants_full_review:
                        _log(line)
                    else:
                        logger.debug("PR #%d: %s", pr.number, line)
            why = interest_reason(pr, pc, effective_config.github_username)
            if not force and not why and (triage is None or not triage.wants_full_review):
                if decisions is not None:
                    decisions["ran"] -= 1
                    decisions[
                        "triage-unavailable" if triage is None else "triage-not-mergeable"
                    ] += 1
                logger.debug("PR #%d: no full review; triage %s", pr.number, triage)
                return []
            if why:
                logger.debug("PR #%d: full review whatever the triage said; %s", pr.number, why)

        # Minimize mode: the policy let it through, but the PR still has to earn
        # a full review. Deterministic interest first (no model call); whatever
        # is left gets one cheap Y/N screen, cached per head + CI/review state.
        if getattr(pc, "minimize_reviews", False) and effective_config is not None and not force:
            from franktheunicorn.review.mergeability import interest_reason
            from franktheunicorn.review.worthiness import (
                blame_touches_operator,
                current_worthiness,
                looks_close_to_mergeable,
                record_worthiness,
                run_worthiness_screen,
            )

            why = interest_reason(pr, pc, effective_config.github_username)
            if not why:
                why = looks_close_to_mergeable(pr)
            if not why:
                why = blame_touches_operator(pr, effective_config.github_username, repo_path)
            if not why:
                screen = current_worthiness(pr)
                # No diff, no screen: an empty-diff verdict would stick to this head.
                if screen is None and pr_diff:
                    if not _still_open():
                        return []
                    screen = run_worthiness_screen(pr, pc, effective_config, pr_diff)
                    if screen is not None:
                        record_worthiness(pr, screen)
                if screen is None:
                    if decisions is not None:
                        decisions["ran"] -= 1
                        decisions["screen-unavailable"] += 1
                    logger.debug("PR #%d: no full review; worthiness screen unavailable", pr.number)
                    return []
                if not screen.worth_reviewing:
                    if decisions is not None:
                        decisions["ran"] -= 1
                        decisions["screen-no"] += 1
                    logger.debug(
                        "PR #%d: no full review; worthiness screen (%s) %s: %s",
                        pr.number,
                        screen.source,
                        screen.verdict,
                        screen.reason,
                    )
                    return []
                _log(f"Worthiness screen ({screen.source}): {screen.verdict}: {screen.reason}")
            else:
                logger.debug("PR #%d: full review without the screen; %s", pr.number, why)

        # The review is going ahead: open (or join) the round for this head.
        # After the gates on purpose — a PR the triage turned away was not
        # reviewed, so that push is not a round.
        try:
            from franktheunicorn.review.rounds import begin_round

            review_round = begin_round(pr, pc, pr_diff, force=force)
            if review_round is not None and review_round.number > 1:
                _log(
                    f"Review round {review_round.number} ({review_round.mode}"
                    f"{', forced: nothing held back' if review_round.forced else ''})"
                )
        except Exception:
            logger.exception("Could not open the review round for PR #%d", pr.number)

        community_ctx = ""
        jira_ctx = ""
        sentry_ctx = ""
        # The external context feeds the LLM review only; an agents-only pass
        # reads the checkout instead.
        try:
            from franktheunicorn.data_access.context_orchestrator import (
                fetch_community_context,
                fetch_jira_context,
                fetch_sentry_context,
            )

            if run_llm_side:
                _log("Fetching external context (JIRA, community, Sentry)...")
                jira_ctx = fetch_jira_context(pr, pc, http_client=diff_http)
                community_ctx = fetch_community_context(
                    pr, pc, operator_config, http_client=diff_http
                )
                sentry_ctx = fetch_sentry_context(pr, operator_config, http_client=diff_http)
        except Exception:
            logger.debug("External context fetch failed for PR #%d", pr.number, exc_info=True)

        # Secondary rescore: apply mailing list signals now that community context is populated.
        if community_ctx:
            try:
                from franktheunicorn.data_access.jira.fetcher import extract_ticket_ids
                from franktheunicorn.scoring.signals import (
                    score_mailing_list_blame_author,
                    score_mailing_list_mention,
                )

                pr_ids: set[str] = set()
                if pr.jira_ticket_id:
                    pr_ids.add(pr.jira_ticket_id)
                if pr.number:
                    pr_ids.add(f"#{pr.number}")
                import contextlib

                with contextlib.suppress(Exception):
                    pr_ids.update(extract_ticket_ids(f"{pr.title} {pr.body}", project_prefix=""))

                ml_boost = score_mailing_list_mention(pr.community_context_cache, pr_ids) or 0
                blame_boost = score_mailing_list_blame_author(pr.community_context_cache) or 0
                if ml_boost or blame_boost:
                    pr.interest_score = min(100.0, pr.interest_score + ml_boost + blame_boost)
                    breakdown: dict[str, object] = dict(pr.score_breakdown or {})
                    if ml_boost:
                        breakdown["mailing_list_mention"] = ml_boost
                    if blame_boost:
                        breakdown["mailing_list_blame_author"] = blame_boost
                    pr.score_breakdown = breakdown
                    pr.save(update_fields=["interest_score", "score_breakdown", "updated_at"])
                    _log(
                        f"Mailing list rescore: +{ml_boost + blame_boost} "
                        f"(mention={ml_boost}, blame={blame_boost})"
                    )
            except Exception:
                logger.debug("Mailing list rescore failed for PR #%d", pr.number, exc_info=True)

        health_ctx = _build_repo_health_context(pr)

        from franktheunicorn.review.prior_comments import fetch_prior_comments

        prior_comments = fetch_prior_comments(forge_client, pc.owner, pc.repo, pr.number)
        if prior_comments:
            _log(f"PR #{pr.number}: {len(prior_comments)} existing comment(s) to avoid restating")

        # Before the reviewers: what became of the earlier rounds' findings.
        # One model call, and only when a re-review round has open ones.
        if (
            run_llm_side
            and review_round is not None
            and review_round.number > 1
            and review_round.followup_at is None
            and effective_config is not None
            and not stub_only(effective_config)
        ):
            try:
                from franktheunicorn.review.rounds import run_followup

                note = run_followup(
                    pr, pc, effective_config, review_round, pr_diff, prior_comments or []
                )
                if note:
                    _log(f"Follow-up on earlier rounds: {note}")
            except Exception:
                logger.exception("Review follow-up failed for PR #%d", pr.number)

        # Skipped when the LLM has already had its turn and we are only here for a
        # reviewer that hasn't. The gate above lets a PR through if *any* expected
        # source is missing, and without this that re-ran the entire LLM pipeline —
        # every backend, full token cost — to chase one absent agent CLI. Worse,
        # create_drafts_from_findings inserts unconditionally, so each pass added a
        # fresh copy of every finding it had already filed. Combined with a
        # conflicted PR (whose CLI source could never be recorded until this
        # commit) that was unbounded duplicate growth, every cycle, forever.
        #
        # force bypasses it: "Force Run Agents" means redo the lot.
        drafts: list[ReviewDraft] = []
        owed = missing_review_sources(
            pr,
            operator_config,
            review_activity_days=getattr(pc, "review_activity_days", 30),
            scope=scope,
        )
        if not run_llm_side:
            pass
        elif stub_only(operator_config):
            # The configured set, not the effective one: that is what owed reads, and
            # a skip here records nothing. Said once at boot.
            logger.debug("PR #%d: LLM review skipped — no llm_backends configured.", pr.number)
        elif force or LLM_REVIEW_SOURCE in owed:
            if not _still_open():
                return []
            _log("Running LLM review pipeline...")
            drafts = draft_review(
                pr,
                pc,
                operator_config=effective_config,
                diff=pr_diff,
                repo_health_context=health_ctx,
                community_context=community_ctx,
                jira_context=jira_ctx,
                sentry_context=sentry_ctx,
                repo_path=repo_path,
                prior_comments=prior_comments,
            )
            _log(f"LLM review complete: {len(drafts)} finding(s) generated")
            logger.info(
                "  PR #%d: score=%.2f, %d drafts generated",
                pr.number,
                pr.interest_score,
                len(drafts),
            )
            record_agent_run(pr, LLM_REVIEW_SOURCE, status="ok", findings=len(drafts))
        else:
            _log("LLM review already done for this PR; running only the missing reviewers.")

        clone_url = _clone_url_for_project(pc, operator_config)

        if run_llm_side and cr_config is not None and (force or "coderabbit" in owed):
            if not _still_open():
                return drafts
            _log("Running CodeRabbit...")
            outcome = _run_coderabbit_for_pr(
                pr,
                cr_config,
                repo_path,
                clone_url,
                project_config=pc,
                operator_config=effective_config,
                diff_http=diff_http,
                can_review=_still_open,
            )
            # The outcome goes into log_lines too: the force-run WorkerCommand
            # log is built from those, and "Running codex..." followed by
            # silence read exactly like a clean run when the reviewer had in
            # fact been skipped for want of a checkout.
            _log(f"CodeRabbit: {outcome}")

        def _run_reviewer(rc: AgentCLIReviewerConfig) -> str:
            if not _still_open():
                return "skipped: upstream PR state does not permit review"
            return _run_agent_cli_for_pr(
                pr,
                rc,
                repo_path,
                clone_url,
                project_config=pc,
                operator_config=effective_config,
                diff_http=diff_http,
                can_review=_still_open,
                prior_comments=prior_comments,
            )

        ran: dict[str, str] = {}
        for reviewer in agent_cli_reviewers:
            # Only what's owed, like the LLM gate above: a paused reviewer coming
            # back must not re-run every other reviewer on the PR. force probes it.
            if not force and reviewer.name not in owed:
                continue
            outcome = _take_agent_cli_turn(
                pr,
                reviewer,
                operator_config,
                force=force,
                run=_run_reviewer,
                ran=ran,
                log=_log,
            )
            _log(f"{reviewer.name}: {outcome}")
            if live_skip is not None:
                return drafts
        if run_llm_side and snowflake_config is not None and (force or "snowflake" in owed):
            if not _still_open():
                return drafts
            _log("Running Snowflake review...")
            outcome = _run_snowflake_for_pr(
                pr,
                snowflake_config,
                repo_path,
                clone_url,
                project_config=pc,
                operator_config=effective_config,
                diff_http=diff_http,
                can_review=_still_open,
            )
            _log(f"Snowflake review: {outcome}")

        if not run_llm_side:
            pass
        elif (
            pc.llm_checks
            and stub_only(effective_config)
            and not any(routed_backend(effective_config, f"check:{name}") for name in pc.llm_checks)
        ):
            # Without this the checks fall back to the stub and file canned drafts.
            # Never configured is said once at boot; a failed preflight is news.
            (logger.warning if disabled_backends else logger.debug)(
                "PR #%d: llm_checks skipped — %s.",
                pr.number,
                "every llm_backends entry failed preflight"
                if disabled_backends
                else "no llm_backends configured",
            )
        elif pc.llm_checks:
            if not _still_open():
                return drafts
            try:
                from franktheunicorn.data_access.github.diff_fetcher import DiffFetcher
                from franktheunicorn.review.checks import run_enabled_checks

                _log("Running LLM checks...")
                check_diff = pr_diff
                if not check_diff:
                    check_diff = (
                        DiffFetcher(client=diff_http).fetch(pc.owner, pc.repo, pr.number).raw_diff
                    )
                check_drafts = run_enabled_checks(
                    pr,
                    check_diff,
                    project_config=pc,
                    # Keep healthy tiers, but remove disabled default backends.
                    operator_config=effective_config,
                    can_review=_still_open,
                    repo_path=repo_path,
                    forge_client=forge_client,
                    prior_comments=prior_comments,
                    force=force,
                )
                # Zero is logged as plainly as N: "the checks ran and the PR is
                # clean" must not read like "the checks never ran".
                _log(f"LLM checks: {len(check_drafts)} finding(s)")
                logger.info("  PR #%d: %d LLM check findings", pr.number, len(check_drafts))
                if check_drafts:
                    # The run's drafts are the review's and the checks': a
                    # force-run that reported only the first said "Generated
                    # 0 finding(s)" over nine new check drafts.
                    drafts = [*drafts, *check_drafts]
            except Exception:
                logger.exception("Error in LLM checks for PR #%d", pr.number)

        _close_round()
        _log("Agent run complete.")
        # Approved-but-critical is recomputed from current state after every
        # run that leaves (or clears) drafts, like the readiness re-score below.
        try:
            from franktheunicorn.review.approved_critical import update_approved_critical

            update_approved_critical(pr, pc)
        except Exception:
            logger.debug("Approved-critical refresh failed for PR #%d", pr.number, exc_info=True)
        _refresh_merge_readiness_after_review(pr, pc, operator_config)
        return drafts
    finally:
        _close_round()
        if close_forge and forge_client is not None:
            forge_client.close()
        if close_http:
            diff_http.close()


def _refresh_merge_readiness_after_review(
    pr: PullRequest, pc: ProjectConfig, operator_config: OperatorConfig | None
) -> None:
    """Re-score merge readiness now that the review has (or hasn't) found things.

    The poller scores readiness before the review pipeline runs, so a PR
    whose review then finds a critical issue — or finds nothing, which is
    the "clean review" signal — would carry a stale verdict until the next
    refresh. No network: it reads the drafts the run just wrote.
    """
    if not pc.merge_readiness.enabled:
        return
    try:
        from franktheunicorn.scoring.merge_readiness import refresh_merge_readiness

        username = operator_config.github_username if operator_config is not None else ""
        refresh_merge_readiness(pr, pc, username or "")
    except Exception:
        logger.debug("Merge readiness re-score failed for PR #%d", pr.number, exc_info=True)


def _drain_worker_commands(
    operator_config: OperatorConfig | None,
    *,
    min_priority: int | None = None,
    deadline_seconds: float | None = None,
) -> None:
    """Run any queued ``WorkerCommand`` rows without waiting for the cycle to end.

    The dashboard tells the operator that a queued action (security triage, a
    forced test run) lands "within seconds", but the drain in ``run_worker``
    only gets a turn once the whole poll cycle is done — minutes on a busy
    repo. Draining between PRs keeps that promise. Never raises: a bad command
    must not abort the poll.

    ``min_priority`` is ``PRIORITY_INTERACTIVE`` at every in-cycle call site:
    those drains exist so operator clicks don't wait behind the cycle, and a
    bulk row (a 577-command re-review sweep) takes exactly as long as the
    work it is trying to jump — claimed here it wedges the cycle for hours
    between polls. Bulk rows drain through the bulk pool (separate threads,
    each in its own checkout lane); the sleep-window drain is interactive-only
    now, and its ``deadline_seconds`` bounds each window to its short commands
    plus at most one long command that overruns the budget.
    """
    if operator_config is None:
        return
    try:
        from franktheunicorn.worker.commands import fail_stuck_commands, process_pending_commands

        # Before claiming anything new. A row left in `running` by a handler that
        # hung rather than crashed is only cleared at worker startup, so in a
        # long-lived worker it deduped every retry of that command forever — the
        # operator kept being told "Reused in-flight" for a run that would never
        # finish. Swept every cycle because that is how often the situation can
        # arise, and it is one indexed query.
        fail_stuck_commands()
        processed = process_pending_commands(
            operator_config, min_priority=min_priority, deadline_seconds=deadline_seconds
        )
        if processed:
            logger.info("Drained %d worker command(s) mid-cycle", processed)
    except Exception:
        logger.exception("Error draining worker commands mid-cycle")


#: How often the interactive thread looks for a button-press to run.
INTERACTIVE_POLL_SECONDS = 2

#: Checkout lane for the interactive thread, so a Spark force-run works in
#: ``<repos>/force-run/apache/spark`` rather than the tree the poll cycle is using.
INTERACTIVE_LANE = "force-run"

#: How long shutdown waits for an in-flight interactive command. Long enough for
#: a triage or a version map, short enough that Ctrl-C still feels like Ctrl-C.
INTERACTIVE_SHUTDOWN_SECONDS = 30


def _interactive_drain_loop(operator_config: OperatorConfig, stop: threading.Event) -> None:
    """Run dashboard-queued commands without waiting for the poll cycle.

    The mid-cycle drains only get a turn *between* PRs and one PR's agent run is
    minutes, so an import or a Force Run clicked at the wrong moment sat in
    ``pending`` long enough to look like nothing happened at all. This thread
    claims nothing below ``PRIORITY_INTERACTIVE``: a bulk row takes exactly as
    long as the cycle it is trying to jump, so picking one up would put this
    thread in the same hole.

    Safe alongside the main drain because a command is claimed by an atomic
    ``pending → running`` flip — the same thing that already made two worker
    processes safe. Never raises: this thread dying silently would be worse than
    the delay it exists to fix.
    """
    from django.db import connection

    from franktheunicorn.review.tool_executor import workspace_lane
    from franktheunicorn.security.queue import PRIORITY_INTERACTIVE
    from franktheunicorn.worker.commands import process_pending_commands

    # Its own checkouts. A force-run detaches HEAD onto the PR head and the
    # verifier onto release branches; doing that in the tree the poll cycle is
    # reading a diff out of produces wrong findings on unrelated PRs, and now that
    # this runs on its own thread the two are genuinely simultaneous.
    #
    # Scoped, not set-and-forget: called directly from a test this would otherwise
    # leave every later checkout in the session pointed at the force-run lane.
    with workspace_lane(INTERACTIVE_LANE):
        while not stop.is_set():
            try:
                processed = process_pending_commands(
                    operator_config, min_priority=PRIORITY_INTERACTIVE
                )
                if processed:
                    logger.info("Interactive queue: ran %d command(s) off-cycle", processed)
            except Exception:
                logger.exception("Interactive command drain failed; continuing")
            finally:
                # Per-thread connection, and a command can run for minutes. Left
                # open it is an idle SQLite handle held across the cycle's writes.
                connection.close()
            stop.wait(INTERACTIVE_POLL_SECONDS)


#: How often each bulk-pool thread looks for work. Longer than the interactive
#: thread's 2s on purpose: the pool is for backlog that takes minutes per item,
#: so a tighter poll just adds SELECTs without moving the queue faster.
BULK_POLL_SECONDS = 5

#: How long shutdown waits for in-flight pool commands. Same reasoning as the
#: interactive thread's join: long enough for a short command to finish, short
#: enough that Ctrl-C still feels like Ctrl-C. A long verification that overruns
#: is abandoned in `running` and recovered by the next worker's stuck sweep.
BULK_POOL_SHUTDOWN_SECONDS = 30


def _bulk_drain_loop(
    operator_config: OperatorConfig, stop: threading.Event, lane_index: int
) -> None:
    """Run bulk WorkerCommands continuously, each pool thread in its own lane.

    The pool is what makes a large import with --verify feasible: a 142-report
    archive at one-thread is days of serial agent time; at N threads it's a
    fraction of that, and the poll cycle keeps running on the main thread because
    the pool is separate. Each thread gets its own checkout lane
    (``bulk-<lane_index>``), so concurrent verifications on the same repo widen
    to separate git worktrees and don't clobber each other's ``git checkout``.

    ``max_priority=PRIORITY_INTERACTIVE`` is the whole point: a pool thread picks
    up only bulk work, so it never steals a button press the interactive thread
    is meant to answer within seconds. Safe alongside the main and interactive
    drains because the claim is the same atomic ``pending → running`` flip.
    Never raises: a pool thread dying silently would be worse than the delay.
    """
    from django.db import connection

    from franktheunicorn.review.tool_executor import workspace_lane
    from franktheunicorn.security.queue import PRIORITY_INTERACTIVE
    from franktheunicorn.worker.commands import process_pending_commands

    try:
        with workspace_lane(f"bulk-{lane_index}"):
            while not stop.is_set():
                try:
                    processed = process_pending_commands(
                        operator_config, max_priority=PRIORITY_INTERACTIVE
                    )
                    if processed:
                        logger.info("Bulk pool lane %d: ran %d command(s)", lane_index, processed)
                except Exception:
                    logger.exception("Bulk command drain failed; continuing")
                finally:
                    # Per-thread connection, and a command can run for minutes. Left
                    # open it is an idle SQLite handle held across other threads' writes.
                    connection.close()
                stop.wait(BULK_POLL_SECONDS)
    except BaseException:
        # The inner loop catches Exception; this is for anything that escapes the
        # with-block (workspace_lane entry, or a BaseException like SystemExit). A
        # pool thread dying silently drops throughput to N-1 with no log, so log
        # it loud before letting the thread go.
        logger.critical(
            "Bulk pool lane %d died; throughput dropped to %d", lane_index, exc_info=True
        )
        raise


#: How often a long cycle re-lists open PRs to drop the ones closed meanwhile
#: and pick up the ones opened meanwhile.
_CLOSED_REAP_INTERVAL_SECONDS = 600.0
_last_closed_reap = float("-inf")
_closed_reap_lock = threading.Lock()


def _reap_closed_prs_if_due(
    clients: Mapping[str, object] | None,
    project_configs: Sequence[object],
    operator_username: str = "",
    operator_config: OperatorConfig | None = None,
    repo_paths: Mapping[str, Path | None] | None = None,
) -> list[tuple[PullRequest, ProjectConfig, object]]:
    """Re-list open PRs at most every 10 minutes: close the gone, ingest the new.

    poll_project lists once per project at the top of the cycle, and a cycle that
    reviews hundreds of PRs runs for hours: everything merged meanwhile stayed on
    the dashboard and got reviewed, and everything *opened* meanwhile was invisible
    until the next cycle. Costs one listing per project (8 calls for Spark).

    With ``operator_username`` the never-seen PRs in the listing are ingested and
    returned as ``(pr, project_config, forge_client)`` for the caller to review
    now; without it this only closes, as it used to.
    """
    global _last_closed_reap
    from franktheunicorn.backends.poller import (
        reap_closed_pull_requests,
        sync_open_pull_requests,
    )
    from franktheunicorn.config.models import ProjectConfig

    new: list[tuple[PullRequest, ProjectConfig, object]] = []
    with _closed_reap_lock:
        if not clients or time.monotonic() - _last_closed_reap < _CLOSED_REAP_INTERVAL_SECONDS:
            return new
        _last_closed_reap = time.monotonic()
    for pc in project_configs:
        if not isinstance(pc, ProjectConfig) or not pc.enabled or pc.forge not in clients:
            continue
        client = clients[pc.forge]
        if _watcher is not None and _watcher.covers(pc):
            # The watcher read this project's changes within the last minute; a
            # full re-listing here would only re-download what it already saw.
            # It stops covering a project whose checks fail or fall behind.
            continue
        try:
            if operator_username:
                closed, prs = sync_open_pull_requests(
                    pc,
                    client,  # type: ignore[arg-type]
                    operator_username,
                    repo_path=(repo_paths or {}).get(pc.full_name),
                    merge_intent=operator_config.merge_intent if operator_config else None,
                    concurrency=_refresh_concurrency(operator_config),
                )
            else:
                closed, prs = reap_closed_pull_requests(pc, client), []  # type: ignore[arg-type]
        except Exception:
            logger.debug("Mid-cycle open-PR sync failed for %s", pc.full_name, exc_info=True)
            continue
        if closed:
            logger.info("%s: %d PR(s) closed upstream mid-cycle, dropped", pc.full_name, closed)
        if prs:
            logger.info(
                "%s: %d PR(s) opened mid-cycle, ingested: %s",
                pc.full_name,
                len(prs),
                ", ".join(f"#{pr.number}" for pr in prs),
            )
        new.extend((pr, pc, client) for pr in prs)
    return new


def _sync_open_prs_mid_cycle(
    clients: Mapping[str, object] | None,
    project_configs: Sequence[object],
    operator_username: str,
    operator_config: OperatorConfig | None,
    *,
    repo_paths: Mapping[str, Path | None],
    reviewed_pks: set[int | None],
    pool: ReviewPool,
) -> None:
    """The throttled reap, queueing every PR it found opened mid-cycle for review.

    New PRs join the back of the review queue — except the operator's own, which
    go to the front: those are the ones somebody is sitting there waiting on.
    Queued here rather than left to the backfill, which is capped and ordered by
    draft count and so might not reach them this cycle.
    """

    from franktheunicorn.worker.review_pool import ReviewItem

    for pr, pc, client in _reap_closed_prs_if_due(
        clients, project_configs, operator_username, operator_config, repo_paths
    ):
        if pr.pk in reviewed_pks:
            continue
        reviewed_pks.add(pr.pk)
        repo_path = _clone_path(pc, repo_paths)
        own = bool(getattr(pr, "is_operator_pr", False))
        logger.info(
            "Queued mid-cycle PR #%d (%s) at the %s of %d pending review(s)",
            pr.number,
            pc.full_name,
            "front" if own else "back",
            pool.pending(),
        )
        pool.submit(ReviewItem(pr, pc, client, repo_path), front=own)


def _clone_path(pc: ProjectConfig, repo_paths: Mapping[str, Path | None] | None) -> Path | None:
    """The project's clone: this cycle's, or the one on disk from an earlier cycle.

    A PR queued before the poll has reached its project (the operator scan runs
    first) still needs a checkout, or its agent CLIs record "no checkout" — which
    no later pass can tell from a real outage.
    """
    from django.conf import settings

    path = (repo_paths or {}).get(pc.full_name)
    if path is None:
        candidate = Path(settings.FRANK_REPOS_DIR) / pc.owner / pc.repo
        path = candidate if candidate.is_dir() else None
    return path


def _review_concurrency(operator_config: OperatorConfig | None) -> int:
    """How many PRs the cycle reviews at once (worker_pool.review_concurrency)."""
    if operator_config is None:
        return 1
    return max(1, operator_config.worker_pool.review_concurrency)


def _review_one(
    item: ReviewItem,
    operator_config: OperatorConfig | None,
    *,
    disabled_backends: frozenset[int],
    diff_http: httpx.Client,
    diff_fetcher: DiffFetcher,
    test_runner: object,
    decisions: Counter[str],
    decisions_lock: threading.Lock,
) -> None:
    """Everything the cycle does for one refreshed PR — on a review runner thread."""
    from django.conf import settings

    from franktheunicorn.review.copypasta import check_copypasta

    pr, pc = item.pr, item.pc
    logger.debug(
        "Processing PR #%d (%s) score=%.2f",
        pr.number,
        pc.full_name,
        getattr(pr, "interest_score", 0.0),
    )
    # Per-item, merged under the lock: Counter's += is not atomic across threads.
    local: Counter[str] = Counter()
    try:
        drafts = process_pr(
            pr,
            pc,
            operator_config,
            disabled_backends=disabled_backends,
            diff_http=diff_http,
            repo_path=item.repo_path,
            forge_client=item.client,  # type: ignore[arg-type]
            decisions=local,
        )
        if item.backfill:
            logger.info("  Backfill PR #%d: %d drafts generated", pr.number, len(drafts))
    finally:
        with decisions_lock:
            decisions.update(local)
    if item.backfill:
        return

    # Differential test verification (§9).
    try:
        test_run = test_runner.run_differential_test(pr, pc, item.repo_path)  # type: ignore[attr-defined]
        if test_run:
            logger.info(
                "  PR #%d: test verdict=%s",
                pr.number,
                test_run.differential_verdict or "pending",
            )
    except Exception:
        logger.exception("Error in test verification for PR #%d", pr.number)

    # Copy-pasta detection (runs even if drafts already exist) — once per head.
    # A refresh is usually CI, labels or the timer, not a push, and the scan is
    # the most CPU this cycle spends per PR: re-running it on an unchanged head
    # is what pinned the worker at a full core with every runner waiting on it.
    if pc.copypasta_enabled:
        repo_path = Path(settings.FRANK_REPOS_DIR) / pc.owner / pc.repo
        last = (pr.agent_runs or {}).get("copypasta")
        scanned_head = last.get("head_sha") if isinstance(last, dict) else None
        if pr.head_sha and scanned_head == pr.head_sha and not last.get("stale"):  # type: ignore[union-attr]
            logger.debug("PR #%d: copy-pasta already scanned head %s", pr.number, pr.head_sha[:12])
        elif repo_path.is_dir():
            try:
                diff = diff_fetcher.fetch(pc.owner, pc.repo, pr.number)
                cp_drafts = check_copypasta(pr, diff, pc, repo_path)
                record_agent_run(pr, "copypasta", status="ok", findings=len(cp_drafts))
                if cp_drafts:
                    logger.info("  PR #%d: %d copy-pasta findings", pr.number, len(cp_drafts))
            except Exception:
                logger.exception("Error in copy-pasta check for PR #%d", pr.number)
        else:
            logger.debug("Repo clone not found at %s, skipping copy-pasta check", repo_path)
    logger.debug("Finished processing PR #%d (%s)", pr.number, pc.full_name)


def _run_cycle(
    clients: Mapping[str, object],
    project_configs: Sequence[object],
    operator_username: str,
    operator_config: OperatorConfig | None = None,
    disabled_backends: frozenset[int] = frozenset(),
) -> None:
    """Run one polling cycle across all configured projects.

    The main thread polls and queues; ``worker_pool.review_concurrency`` runner
    threads review (see ``worker/review_pool.py``). The pool is owned here so its
    threads are stopped however the cycle ends.
    """
    from franktheunicorn.worker.review_pool import ReviewPool

    with ReviewPool(_review_concurrency(operator_config)) as pool:
        _run_cycle_in(
            pool, clients, project_configs, operator_username, operator_config, disabled_backends
        )


def _wait_for_reviews(pool: ReviewPool, tick: Callable[[], None], phase: str) -> None:
    """Wait out the runners after *phase*, saying how much there is to wait for."""
    pending = pool.pending()
    if pending:
        logger.info(
            "Waiting on %d PR review(s) from the %s phase (%d runner(s))",
            pending,
            phase,
            pool.size,
        )
    pool.wait_idle(tick)


def _run_cycle_in(
    pool: ReviewPool,
    clients: Mapping[str, object],
    project_configs: Sequence[object],
    operator_username: str,
    operator_config: OperatorConfig | None,
    disabled_backends: frozenset[int],
) -> None:
    """The cycle itself; ``_run_cycle`` owns *pool*. Run one polling cycle across
    all configured projects.

    ``clients`` maps forge-name → ``ForgeClient``. Projects are dispatched
    to their respective forge client based on ``ProjectConfig.forge``.
    Projects whose forge is not in the map are skipped with a warning.
    ``disabled_backends`` is a set of indices into ``operator_config.llm_backends``
    that failed preflight and should be excluded for this run.
    """
    from django.conf import settings

    from franktheunicorn.backends.poller import poll_project
    from franktheunicorn.config.models import ProjectConfig
    from franktheunicorn.data_access.github.diff_fetcher import DiffFetcher
    from franktheunicorn.security.queue import PRIORITY_INTERACTIVE
    from franktheunicorn.worker.test_runner import TestRunner

    global _last_closed_reap
    # poll_project reaps every project below; the mid-cycle reap starts counting here.
    _last_closed_reap = time.monotonic()

    # Shared HTTP client for diff fetching (copypasta + dependency changelogs).
    # NOTE: DiffFetcher is currently GitHub-specific (talks to api.github.com).
    # For non-GitHub projects, the LLM-checks/copypasta/changelog code paths
    # below will silently fall through. Tracked as a follow-up; see review
    # comment on PR #75.
    diff_http = _shared_http_client(operator_config)
    # Adaptive limiter (SQLite bucket + X-RateLimit-Remaining headers) for
    # this client's GitHub calls — per the rate-limiting convention in CLAUDE.md.
    rate_limiter = None
    try:
        from django.conf import settings as _settings

        from franktheunicorn.data_access.rate_limiter import GitHubRateLimiter

        rate_limiter = GitHubRateLimiter(Path(_settings.DATA_DIR) / "rate_limits.sqlite")
    except Exception:
        logger.debug("Could not initialize GitHub rate limiter", exc_info=True)
    diff_fetcher = DiffFetcher(client=diff_http, rate_limiter=rate_limiter)
    test_runner = TestRunner()

    # Every PR this cycle touched, skipped or not: the shepherding and
    # dependency-changelog passes read stored state, so an unchanged PR is still
    # theirs to look at.
    all_prs: list[object] = []
    pr_to_config: dict[int, ProjectConfig] = {}
    # Only the PRs that actually went through process_pr. The review backfill
    # excludes these — a skipped PR with no drafts (ingested via lookup_pr, or
    # one whose earlier review failed) has to stay eligible for it, or nothing
    # reviews it until its upstream updated_at moves.
    reviewed_pks: set[int | None] = set()
    # Why each PR did or didn't get an agent run, aggregated into one line at the
    # end of the cycle. "I'm not seeing any agent ingestions" was unanswerable
    # from the log before this: the common skips were silent or DEBUG-only, so a
    # cycle that reviewed nothing and a cycle that never ran looked identical.
    decisions: Counter[str] = Counter()
    seen_prs = 0
    refreshed_prs = 0
    # Per-project local clone, kept for the backfill pass after the poll loop.
    repo_paths: dict[str, Path | None] = {}

    from franktheunicorn.worker.review_pool import ReviewItem

    decisions_lock = threading.Lock()

    def review(item: ReviewItem) -> None:
        _review_one(
            item,
            operator_config,
            disabled_backends=disabled_backends,
            diff_http=diff_http,
            diff_fetcher=diff_fetcher,
            test_runner=test_runner,
            decisions=decisions,
            decisions_lock=decisions_lock,
        )

    def operator_scan(*, force: bool = False) -> None:
        # Own/reviewed/mentioned PRs: at the start of the cycle and then, per
        # watched user, every operator_scan_minutes (search users) or
        # watch.search_backstop_minutes (users read through notifications) from
        # the main thread's turns.
        nonlocal refreshed_prs
        take_watcher_handoffs()
        if not operator_username:
            return
        users = _search_users_due(operator_config, operator_username, force=force)
        if not users:
            return
        try:
            found = _scan_operator_prs(
                clients,
                operator_username,
                operator_config,
                project_configs,
                repo_paths=repo_paths,
                users=users,
            )
        except Exception:
            logger.exception("Own/involved PR scan failed")
            return
        queued_front = queued_back = 0
        for hit in found:
            pr = hit.pr
            if pr.pk not in pr_to_config:
                all_prs.append(pr)
                pr_to_config[pr.pk] = hit.pc
            # Only what this scan refreshed and is still open; and never a PR this
            # cycle already queued — two runners on one PR would both review it.
            if not hit.refreshed or pr.state != "open" or pr.pk in reviewed_pks:
                continue
            refreshed_prs += 1
            reviewed_pks.add(pr.pk)
            own = bool(getattr(pr, "is_operator_pr", False))
            if own:
                queued_front += 1
            else:
                queued_back += 1
            pool.submit(
                ReviewItem(pr, hit.pc, hit.client, _clone_path(hit.pc, repo_paths)), front=own
            )
        if queued_front or queued_back:
            logger.info(
                "Own/involved PR scan queued %d PR(s) for review: %d of yours at the front, "
                "%d at the back",
                queued_front + queued_back,
                queued_front,
                queued_back,
            )

    def take_watcher_handoffs() -> None:
        # PRs the watcher thread ingested or refreshed since the last turn. It
        # has already written them to the database; queueing them for review is
        # the cycle's, since the pool and its dedup belong to this thread.
        watcher = _watcher
        if watcher is None:
            return
        for handoff in watcher.drain_for_review():
            pr = handoff.pr
            if pr.pk not in pr_to_config:
                all_prs.append(pr)
                pr_to_config[pr.pk] = handoff.pc
            if pr.pk in reviewed_pks:
                continue
            reviewed_pks.add(pr.pk)
            pool.submit(
                ReviewItem(pr, handoff.pc, handoff.client, _clone_path(handoff.pc, repo_paths)),
                front=handoff.own,
            )

    def mid_cycle_tick() -> None:
        # The main thread's turn while the runners review: pick up PRs opened
        # since the poll (and drop the closed ones), refresh the operator's own
        # and mentioned PRs when due, and answer button presses.
        operator_scan()
        _sync_open_prs_mid_cycle(
            clients,
            project_configs,
            operator_username,
            operator_config,
            repo_paths=repo_paths,
            reviewed_pks=reviewed_pks,
            pool=pool,
        )
        _schedule_branch_ci(project_configs)
        _schedule_comment_cleanup(project_configs)
        _drain_worker_commands(operator_config, min_priority=PRIORITY_INTERACTIVE)

    pool.work = review
    pool.start()
    if not pool.inline:
        logger.info("Reviewing with %d concurrent runner(s) this cycle", pool.size)

    # Branch CI rides on a bulk thread; queue it first so a broken master is
    # read while the poll works through the listings.
    _schedule_branch_ci(project_configs)
    _schedule_comment_cleanup(project_configs)

    # The operator's PRs first: the runners start on them while the main thread
    # works through the project listings, and a PR refreshed here is "unchanged"
    # to the poll a minute later, so it is not fetched twice.
    operator_scan(force=True)

    for pc in project_configs:
        if not isinstance(pc, ProjectConfig) or not pc.enabled:
            logger.debug(
                "Skipping project config %r (not a ProjectConfig or disabled)",
                getattr(pc, "owner", "?"),
            )
            continue
        client = clients.get(pc.forge)
        if client is None:
            logger.warning(
                "No client registered for forge %r; skipping %s/%s",
                pc.forge,
                pc.owner,
                pc.repo,
            )
            continue
        try:
            logger.info(
                "PR poll: %s/%s (forge=%s, as=%s)",
                pc.owner,
                pc.repo,
                pc.forge,
                operator_username or "?",
            )

            # Ensure local repo clone exists and is fetched (v1.25).
            repo_path: Path | None = None
            try:
                from franktheunicorn.worker.repo_manager import ensure_repo

                logger.info("Repo sync: %s/%s — ensuring local clone ...", pc.owner, pc.repo)
                repo_path = ensure_repo(Path(settings.FRANK_REPOS_DIR), pc.owner, pc.repo)
                logger.debug("Repo clone ready at %s", repo_path)
            except Exception:
                logger.debug(
                    "Repo checkout failed for %s/%s; blame will be skipped",
                    pc.owner,
                    pc.repo,
                    exc_info=True,
                )
            # The backfill reviews PRs after this loop and needs the same
            # clones the per-PR reviews used — without one its agent CLIs
            # skip and every backfilled PR records no-checkout forever.
            repo_paths[f"{pc.owner}/{pc.repo}"] = repo_path

            # Repo health analysis: run (or refresh) when stale or missing.
            logger.debug("Checking repo health snapshot for %s/%s ...", pc.owner, pc.repo)
            _maybe_refresh_repo_health(pc, repo_path)

            logger.debug("Calling poll_project for %s/%s ...", pc.owner, pc.repo)
            project_skipped: list[object] = []
            prs = poll_project(
                client=client,  # type: ignore[arg-type]
                project_config=pc,
                operator_username=operator_username,
                repo_path=repo_path,
                skipped_prs=project_skipped,  # type: ignore[arg-type]
                merge_intent=operator_config.merge_intent if operator_config else None,
                concurrency=_refresh_concurrency(operator_config),
            )
            logger.info(
                "Polled %s/%s: %d refreshed, %d unchanged",
                pc.owner,
                pc.repo,
                len(prs),
                len(project_skipped),
            )
            seen_prs += len(prs) + len(project_skipped)
            refreshed_prs += len(prs)
            # Unchanged PRs still belong to this cycle for the passes that read
            # stored state rather than re-fetching it.
            for skipped in project_skipped:
                all_prs.append(skipped)
                pr_to_config[skipped.pk] = pc  # type: ignore[attr-defined]
            for pr in prs:
                all_prs.append(pr)
                pr_to_config[pr.pk] = pc
                # The operator scan runs first and may have queued it already;
                # two runners on one PR would both review it.
                if pr.pk in reviewed_pks:
                    continue
                reviewed_pks.add(pr.pk)
                pool.submit(ReviewItem(pr, pc, client, repo_path))
            if pool.inline:
                # Inline the reviews already ran; give the mid-cycle sync and the
                # button presses the turn between projects they used to get per PR.
                mid_cycle_tick()
        except Exception:
            logger.exception("Error polling %s/%s", pc.owner, pc.repo)

        # Also drain per project: with the runners reviewing, the main thread's
        # turn comes between projects (and in the wait below). The operator scan
        # takes the same turn when due — polling Spark alone can take a while.
        _drain_worker_commands(operator_config, min_priority=PRIORITY_INTERACTIVE)
        operator_scan()
        _schedule_branch_ci(project_configs)
        _schedule_comment_cleanup(project_configs)

    # Every project is polled; now wait for the runners, taking the mid-cycle
    # sync's and the button presses' turns while they work.
    _wait_for_reviews(pool, mid_cycle_tick, "poll")

    # The scan and the poll can both hand over the same PR; the passes below
    # draft per PR, so each gets it once — the latest copy, which is the freshest.
    all_prs[:] = list({getattr(pr, "pk", id(pr)): pr for pr in all_prs}.values())

    # Fetch dependency changelogs reusing the same HTTP client.
    _fetch_dependency_changelogs_for_cycle(
        all_prs, pr_to_config, diff_fetcher, diff_http, rate_limiter=rate_limiter
    )

    # Shepherding pass for operator's own PRs (v2 — §2.3).
    if operator_config is not None:
        _run_shepherding_pass(all_prs, pr_to_config, operator_config)

    # CI Failures queue: find the PRs whose CI is red and queue their
    # classification. Independent of the review gates above and of merge
    # readiness — a PR nobody reviewed or approved is exactly the one whose
    # author is waiting to be told why CI failed.
    _run_ci_failure_pass(project_configs)
    _run_fork_setup_pass(project_configs)

    _drain_worker_commands(operator_config, min_priority=PRIORITY_INTERACTIVE)

    # Security email ingestion.
    if operator_config is not None:
        _poll_security_emails(operator_config)

    # Scheduled introduced-CVE scan: queue any project whose cadence is due.
    # Cheap (one SELECT per project, no agent work here) so it's fine in-cycle.
    if operator_config is not None:
        _schedule_introduced_scans(operator_config)

    # Scheduled variant-analysis scan: queue any project whose cadence is due.
    if operator_config is not None:
        _schedule_variant_scans(operator_config)

    # The backfill can be many LLM reviews; don't make a queued triage wait
    # behind it. (The operator scan runs from the main thread's turns now — at
    # the start of the cycle, between projects and in the waits — not here.)
    _drain_worker_commands(operator_config, min_priority=PRIORITY_INTERACTIVE)

    # Backfill pass: draft reviews for open PRs that were ingested (e.g. via
    # lookup_pr) or skipped as unchanged, and still have no drafts. Cheap for
    # the ones that shouldn't be reviewed — process_pr's drafts-exist, wip and
    # auto_review_policy gates all return before any network work.
    _backfill_unreviewed_prs(
        already_polled_pks=reviewed_pks,
        project_configs=project_configs,
        operator_config=operator_config,
        disabled_backends=disabled_backends,
        diff_http=diff_http,
        clients=clients,
        decisions=decisions,
        repo_paths=repo_paths,
        submit=pool.submit,
    )
    _wait_for_reviews(pool, mid_cycle_tick, "backfill")

    # Alert mode: working-overlap + security-report alerts, batched email.
    # Runs last so PRs and reports ingested anywhere in this cycle are seen.
    if operator_config is not None:
        from franktheunicorn.alerts.service import run_alert_sweep

        run_alert_sweep(project_configs, operator_config)

    _log_cycle_summary(seen_prs, refreshed_prs, decisions)
    diff_http.close()


def _log_cycle_summary(seen: int, refreshed: int, decisions: Counter[str]) -> None:
    """One line saying what the cycle actually did, and why it didn't do more.

    This exists because the answer to "no agent ingestions have happened" was not
    in the log. Every gate that declines a review is a deliberate,
    correctly-configured behaviour, and between them they can decline all of them
    — silently. So the counts go in one place, and when nothing ran at all the
    dominant reason gets spelled out with the knob that changes it.
    """
    ran = decisions.get("ran", 0)
    skipped = {reason: n for reason, n in decisions.items() if reason != "ran"}
    detail = ", ".join(f"{reason} {n}" for reason, n in sorted(skipped.items())) or "none"
    logger.info(
        "Cycle summary: %d PR(s) seen, %d refreshed; agent runs: %d ran, %d skipped (%s)",
        seen,
        refreshed,
        ran,
        sum(skipped.values()),
        detail,
    )
    if ran or not skipped:
        return
    # Nothing reviewed and something declined it: name the biggest gate and how to
    # open it, rather than leaving the operator to read the source.
    reason, count = max(skipped.items(), key=lambda kv: (kv[1], kv[0]))
    advice = _SKIP_ADVICE.get(reason, "See the DEBUG log for the per-PR reason.")
    logger.warning(
        "No agent ran this cycle. The commonest reason was %r (%d PR(s)). %s",
        reason,
        count,
        advice,
    )


#: What to do about each gate, for the "nothing ran" warning above. Kept next to
#: the summary rather than in ``ReviewSkip`` because this is advice about the
#: whole cycle ("all of them were already reviewed" is fine; "all of them were
#: filtered by policy" probably isn't what the operator wanted).
_SKIP_ADVICE = {
    "closed": "The PRs were closed or merged; normal reviews require an open PR.",
    "state-unavailable": "The forge could not confirm the PRs are open; those reviews "
    "are deferred until a fresh state read succeeds.",
    "already-reviewed": "That is the steady state — every open PR already has drafts.",
    "wip": "Every candidate is in the wip queue (draft, or a WIP title).",
    "policy-none": "auto_review_policy is 'none' in the project YAML; set it to 'all' "
    "or 'mentioned_or_authored' to auto-review.",
    "triage-not-mergeable": "auto_review_policy is 'triage' and the mergeability triage "
    "called none of them close; that is the policy working. Use 'all' to review every PR.",
    "triage-unavailable": "No mergeability triage answered (no diff, or every "
    "mergeability_triage.backends entry failed); those PRs are retried next cycle.",
    "not-involved": "auto_review_policy is 'mentioned_or_authored' and none of these PRs "
    "involve you or match a review_areas_of_interest entry with auto_review: true; set "
    "auto_review_policy: all in the project YAML to review every PR.",
    "conflicted": "The conflicted PRs were filed a rebase-needed draft and skipped; "
    "they are reviewed after the rebase, or on demand via Force Run Agents.",
    "screen-no": "minimize_reviews is on and the cheap worthiness screen said these PRs "
    "don't earn a full review — that is the flag working. Force Run Agents reviews "
    "one on demand.",
    "screen-unavailable": "minimize_reviews is on but no worthiness backend answered; "
    "those PRs are retried next cycle. Check review_worthiness in operator.yaml.",
    "settling": "Those PRs were pushed within their quiet window; the review runs on "
    "the next cycle after it lapses. Set fresh_pr_quiet_minutes / "
    "rereview_quiet_minutes to 0 in the project YAML to review immediately.",
}


@dataclass
class OperatorScanHit:
    """One PR the operator scan found in a configured project.

    ``refreshed`` says whether this scan re-fetched it; an unchanged hit is the
    stored row, still the operator's PR for the passes that read stored state.
    """

    pr: PullRequest
    pc: ProjectConfig
    client: object
    label: str
    refreshed: bool


#: The scan's three searches, in the order they are run and their hits refreshed:
#: by how much it costs the operator to miss one, so a scan that gives up part-way
#: leaves the important sets landed. Their own PRs, then the ones they already
#: reviewed and are on the hook to re-check, then the wide mention sweep.
_OPERATOR_SEARCHES = (
    ("authored", "search_prs_authored_by"),
    ("reviewed", "search_prs_reviewed_by"),
    ("involved", "search_prs_involving"),
)


def _refresh_concurrency(operator_config: OperatorConfig | None) -> int:
    """How many PRs the cycle refreshes at once (worker_pool.refresh_concurrency)."""
    if operator_config is None:
        return 1
    return max(1, operator_config.worker_pool.refresh_concurrency)


def _scan_operator_prs(
    clients: Mapping[str, object],
    operator_username: str,
    operator_config: OperatorConfig | None,
    project_configs: Sequence[object] | None = None,
    *,
    repo_paths: Mapping[str, Path | None] | None = None,
    users: Sequence[tuple[str, str]] | None = None,
) -> list[OperatorScanHit]:
    """Find the operator's own open PRs, the ones they reviewed, and the rest; refresh the moved.

    *users* are the ``(forge, login)`` pairs to search for (``watch.users``,
    whichever are due); an empty forge searches every forge, and None is the
    operator on every forge. Routing stays the operator's either way.

    Three searches per forge, not one. ``search_prs_authored_by`` asks for the
    operator's own PRs by name, ``search_prs_reviewed_by`` for the ones they have
    already put judgement into (GitHub's own ``reviewed-by:@me`` filter — and not a
    subset of the others, since an approve-only review need not make you a
    commenter), and ``search_prs_involving`` is the wider
    mentioned/assigned/review-requested sweep. They used to be a single
    ``involves:`` query, and that quietly under-served the more important half:
    ``involves:`` returns every thread the operator has ever commented on, one
    page of it, so on a busy account their own PRs could be crowded out of the
    result set entirely — and it is their own PRs that the shepherding pass, the
    merge queue and the "Your PRs" queue are all built on.

    The searches are account-wide; only enabled project YAML is refreshed, and
    only on the forge that project is configured for.

    A hit is refreshed only when it moved: ``poller.plan_search_hit_refresh``
    runs it through the poll's own unchanged-PR test (``updated_at``, the
    fields the hit carries, a degraded row, and the refresh timer — an hour for
    the operator's own PRs). Refreshing every hit every time was a few hundred
    PRs of per-PR reads for an account that had mostly not changed. The refresh
    itself is the poll's (``refresh_pull_request_by_number``), so blame-informed
    scoring, stale-marking on a push and ``last_polled_at`` all apply — and it
    runs ``worker_pool.refresh_concurrency`` PRs at a time.

    Returns every hit in a configured project, refreshed or not, own PRs first;
    the cycle queues the refreshed ones for review and hands all of them to the
    passes that read stored state. One PR failing costs only that PR.
    """
    from django.conf import settings

    from franktheunicorn.backends.poller import (
        SearchHitPlan,
        plan_search_hit_refresh,
        refresh_pull_request_by_number,
    )
    from franktheunicorn.config.loader import load_project_configs
    from franktheunicorn.config.models import ProjectConfig
    from franktheunicorn.core.concurrency import map_ordered
    from franktheunicorn.core.models import PullRequest as PullRequestModel

    if project_configs is None:
        project_configs = load_project_configs(getattr(settings, "FRANK_PROJECTS_DIR", ""))
    by_name: dict[tuple[str, str], ProjectConfig] = {
        (pc.owner.lower(), pc.repo.lower()): pc
        for pc in project_configs
        if isinstance(pc, ProjectConfig) and pc.enabled
    }
    if not by_name:
        logger.info("Own/involved PR scan skipped: no configured projects")
        return []

    # Hits per (forge, project), in search order, deduped across the searches and
    # forges: an authored PR that also mentions the operator is one refresh.
    seen: set[tuple[str, str, int]] = set()
    found: dict[str, int] = {}
    skipped_unconfigured = 0
    hits: dict[tuple[str, str], list[tuple[str, dict[str, Any]]]] = {}
    configs: dict[tuple[str, str], ProjectConfig] = {}
    wanted = list(users) if users is not None else [("", operator_username)]
    for forge_name, client in clients.items():
        searches = [
            (user, label, method)
            for user_forge, user in wanted
            if user_forge in ("", forge_name)
            for label, method in _OPERATOR_SEARCHES
        ]
        for user, label, method in searches:
            finder = getattr(client, method, None)
            if finder is None:
                continue
            try:
                items = finder(user)
            except Exception:
                # WARNING: a failed search is a set of PRs that silently stops
                # refreshing, which is the complaint this scan exists to answer.
                logger.warning(
                    "%s PR search failed on forge %s; those PRs are not refreshed until "
                    "the next scan",
                    label.capitalize(),
                    forge_name,
                    exc_info=True,
                )
                continue
            for item in items:
                if not item.get("pull_request"):  # a plain issue
                    continue
                # e.g. "https://api.github.com/repos/apache/spark"
                parts = str(item.get("repository_url", "")).rstrip("/").rsplit("/", 2)
                number = item.get("number")
                if len(parts) < 3 or not number:
                    logger.debug("Unparseable search hit %r; skipping", item.get("url"))
                    continue
                key = (parts[-2].lower(), parts[-1].lower(), int(number))
                if key in seen:
                    continue
                seen.add(key)
                found[label] = found.get(label, 0) + 1
                pc = by_name.get(key[:2])
                if pc is None or pc.forge != forge_name:
                    skipped_unconfigured += 1
                    continue
                hits.setdefault((forge_name, pc.full_name), []).append((label, item))
                configs[(forge_name, pc.full_name)] = pc

    # Plan on this thread: it creates rows and contributor caches on first sight.
    plans: dict[tuple[str, str], tuple[SearchHitPlan, ProjectConfig, object]] = {}
    for (forge_name, full_name), project_hits in hits.items():
        pc = configs[(forge_name, full_name)]
        client = clients[forge_name]
        try:
            plan = plan_search_hit_refresh(
                client,  # type: ignore[arg-type]
                pc,
                [item for _, item in project_hits],
            )
        except Exception:
            logger.warning(
                "Could not plan the own/involved refresh for %s", full_name, exc_info=True
            )
            continue
        plans[(forge_name, full_name)] = (plan, pc, client)

    labels = {
        (forge_name, full_name, int(item["number"])): label
        for (forge_name, full_name), project_hits in hits.items()
        for label, item in project_hits
    }
    order = {label: i for i, (label, _) in enumerate(_OPERATOR_SEARCHES)}
    to_refresh = sorted(
        (
            (forge_name, full_name, number)
            for (forge_name, full_name), (plan, _, _) in plans.items()
            for number in plan.refresh
        ),
        key=lambda k: order[labels[k]],
    )

    merge_intent = operator_config.merge_intent if operator_config else None

    def refresh(key: tuple[str, str, int]) -> PullRequest:
        plan, pc, client = plans[key[:2]]
        return refresh_pull_request_by_number(
            client,  # type: ignore[arg-type]
            plan.project,
            pc,
            key[2],
            operator_username,
            repo_path=_clone_path(pc, repo_paths),
            merge_intent=merge_intent,
        )

    result: list[OperatorScanHit] = []
    failed = 0
    for outcome in map_ordered(
        refresh, to_refresh, _refresh_concurrency(operator_config), name="own-scan"
    ):
        forge_name, full_name, number = outcome.item
        _, pc, client = plans[(forge_name, full_name)]
        if outcome.error is not None or outcome.result is None:
            failed += 1
            logger.warning(
                "Could not refresh %s PR %s#%d; it keeps its stored state until the next scan",
                labels[outcome.item],
                full_name,
                number,
                exc_info=outcome.error,
            )
            continue
        result.append(OperatorScanHit(outcome.result, pc, client, labels[outcome.item], True))

    unchanged = 0
    for (forge_name, full_name), (plan, pc, client) in plans.items():
        if not plan.unchanged:
            continue
        rows = PullRequestModel.objects.filter(project=plan.project, number__in=plan.unchanged)
        for pr in rows.select_related("project"):
            unchanged += 1
            label = labels[(forge_name, full_name, pr.number)]
            result.append(OperatorScanHit(pr, pc, client, label, False))
    result.sort(key=lambda hit: order[hit.label])

    logger.info(
        "Own/involved PR scan for %s: %d distinct PR(s) found (%s); %d refreshed, "
        "%d unchanged, %d failed, %d skipped (not a configured project).",
        ", ".join(user for _, user in users)
        if users
        else (operator_username or "(username not set)"),
        len(seen),
        ", ".join(f"{label} {found.get(label, 0)}" for label, _ in _OPERATOR_SEARCHES),
        len(to_refresh) - failed,
        unchanged,
        failed,
        skipped_unconfigured,
    )
    return result


@dataclass
class _ScanClock:
    """When a running cycle last searched for each watched user (monotonic seconds).

    An object rather than a rebound module global: the cycle's main thread is the
    only writer, and tests reset it with ``reset()``.
    """

    last: dict[str, float] = field(default_factory=dict)

    def reset(self) -> None:
        self.last.clear()


_operator_scan_clock = _ScanClock()


def _search_users_due(
    operator_config: OperatorConfig | None, operator_username: str, *, force: bool
) -> list[tuple[str, str]]:
    """The watched users whose searches are due now; claims them.

    A user the watcher reads through notifications is searched every
    ``watch.search_backstop_minutes`` — notifications say what moved, the
    searches say what the whole set is. Everyone else every
    ``worker_pool.operator_scan_minutes``. *force* (the start of a cycle) is
    every user. Returns ``(forge, login)``; an empty forge is every forge.
    """
    from franktheunicorn.config.models import WatchConfig

    watch = operator_config.watch if operator_config else WatchConfig()
    scan_minutes = operator_config.worker_pool.operator_scan_minutes if operator_config else 10
    watcher = _watcher
    now = time.monotonic()
    due: list[tuple[str, str]] = []
    for entry in watch.users_for(operator_username):
        by_notifications = watcher is not None and watcher.reads_notifications(
            entry.notifications_forge, entry.user
        )
        minutes = watch.search_backstop_minutes if by_notifications else scan_minutes
        key = f"{entry.forge}/{entry.user.lower()}"
        if not force and now - _operator_scan_clock.last.get(key, float("-inf")) < (
            max(0, minutes) * 60
        ):
            continue
        _operator_scan_clock.last[key] = now
        due.append((entry.forge, entry.user))
    return due


#: Reviews the backfill will start in one cycle.
#:
#: The candidate set is now every open PR the poll didn't refresh, because the
#: per-PR decision moved to review_skip_reason where the run records are visible.
#: That is correct and unbounded, so it needs a ceiling: without one, the first
#: cycle after enabling a new reviewer would try to review every open PR in the
#: database back to back, at LLM cost, with the poll cycle stalled behind it.
#: Ordered by draft_count then score, so the cap spends itself on the PRs nothing
#: has said anything about yet.
MAX_BACKFILL_REVIEWS_PER_CYCLE = 25


def _backfill_unreviewed_prs(
    already_polled_pks: set[int | None],
    project_configs: Sequence[object],
    operator_config: OperatorConfig | None,
    disabled_backends: frozenset[int],
    diff_http: httpx.Client,
    clients: Mapping[str, object] | None = None,
    decisions: Counter[str] | None = None,
    repo_paths: Mapping[str, Path | None] | None = None,
    submit: Callable[[ReviewItem], None] | None = None,
) -> None:
    """Draft reviews for open PRs in the DB that have no review drafts yet.

    With *submit* (the cycle's review pool) the reviews are queued rather than
    run here, and the caller waits for them; without it they run inline.

    Handles PRs ingested via lookup_pr or other paths that bypass the normal
    poll cycle (which only sees PRs currently open on the forge).

    ``clients`` maps forge-name → ``ForgeClient`` so the diff is fetched from
    each PR's configured forge; when absent, ``process_pr`` falls back to the
    public-GitHub dual-path fetcher. ``repo_paths`` maps full name → the
    project's local clone from this cycle's poll loop: without it the agent
    CLIs skip ("no usable checkout") and every backfilled PR records a
    no-checkout that no later pass can distinguish from a real outage —
    phantom dark backends, forever.
    """
    from django.db.models import Count

    from franktheunicorn.config.loader import get_project_config
    from franktheunicorn.config.models import ProjectConfig
    from franktheunicorn.core.models import PullRequest as PullRequestModel

    # Candidates are every open non-wip PR this cycle didn't already poll. The
    # per-PR decision is review_skip_reason's, via process_pr — the old query
    # filtered to draft_count=0 and made that decision itself, wrongly in both
    # directions: a PR whose LLM review produced findings while its agent CLI
    # failed counted as reviewed and was never retried, and a PR every reviewer
    # had passed cleanly counted as unreviewed and was re-reviewed every cycle.
    #
    # draft_count is still annotated and still orders the queue: PRs nothing has
    # said anything about go first, so a bounded cycle spends its budget there.
    backfill_qs = (
        PullRequestModel.objects.filter(state="open")
        .exclude(pk__in={pk for pk in already_polled_pks if pk is not None})
        .exclude(queue="wip")
        .annotate(draft_count=Count("review_drafts"))
        .select_related("project")
        .order_by("draft_count", "-interest_score")
    )

    # Build a quick lookup: full_name → ProjectConfig, from the configs that
    # were already loaded for this cycle.
    config_by_name: dict[str, ProjectConfig] = {}
    for pc in project_configs:
        if isinstance(pc, ProjectConfig) and pc.enabled:
            config_by_name[f"{pc.owner}/{pc.repo}"] = pc

    considered = reviewed = 0
    for pr in backfill_qs.iterator(chunk_size=100):
        if reviewed >= MAX_BACKFILL_REVIEWS_PER_CYCLE:
            logger.info(
                "Backfill stopped at its %d-review cap; the rest are next cycle.",
                MAX_BACKFILL_REVIEWS_PER_CYCLE,
            )
            break
        full_name = pr.project.full_name if hasattr(pr.project, "full_name") else str(pr.project)
        pc = config_by_name.get(full_name) or get_project_config(full_name)
        if not isinstance(pc, ProjectConfig):
            logger.debug(
                "No project config for %s, skipping backfill of PR #%d", full_name, pr.number
            )
            continue

        # Asked here rather than left to process_pr, so a PR that needs nothing
        # costs one query and no log line. Dropping the query's draft_count filter
        # made the candidate set every open PR in the database, and an INFO line
        # each would be ~900 a cycle on Spark — breaking the same "per-PR detail
        # stays at DEBUG" rule this work added to CLAUDE.md.
        considered += 1
        if review_skip_reason(pr, pc, operator_config, force=False) is not None:
            continue

        reviewed += 1
        logger.info("Backfilling review for PR #%d (%s)", pr.number, full_name)
        forge_client = clients.get(pc.forge) if clients else None
        if submit is not None:
            from franktheunicorn.worker.review_pool import ReviewItem

            already_polled_pks.add(pr.pk)
            submit(
                ReviewItem(
                    pr,
                    pc,
                    forge_client,
                    (repo_paths or {}).get(full_name),
                    backfill=True,
                )
            )
            continue
        try:
            drafts = process_pr(
                pr,
                pc,
                operator_config,
                disabled_backends=disabled_backends,
                forge_client=forge_client,  # type: ignore[arg-type]
                diff_http=diff_http,
                decisions=decisions,
                repo_path=(repo_paths or {}).get(full_name),
            )
            logger.info("  Backfill PR #%d: %d drafts generated", pr.number, len(drafts))
        except Exception:
            logger.exception("Error backfilling review for PR #%d", pr.number)
    if considered:
        logger.info("Backfill: %d PR(s) considered, %d reviewed.", considered, reviewed)


def _run_ci_failure_pass(project_configs: Sequence[object]) -> None:
    """Queue CI-failure classification for projects with ``ci_failure.enabled``.

    Database work only: give each failing PR a row for its current head and
    queue up to ``ci_failure.max_per_run`` of the unclassified ones at bulk
    priority. The reading (the run's jobs, their logs, a model call for what no
    rule explains) is the ``classify_pr_ci`` worker command, on the bulk pool,
    so a project with two hundred red PRs does not hold up the poll.

    A project that has not opted in is skipped without a line: nothing is
    configured for it to do, and the tab says how to turn it on.
    """
    try:
        from franktheunicorn.review.ci_failure import run_pass

        results = run_pass(project_configs)
    except Exception:
        logger.exception("CI-failure pass failed")
        return
    if not results:
        logger.debug("CI-failure pass: no project has ci_failure.enabled")


def _run_fork_setup_pass(project_configs: Sequence[object]) -> None:
    """Queue the Fork Setup sweep when any project has ``fork_setup.enabled``.

    One targetless command at bulk priority; the reading (a runs listing per
    project, a few fork reads per new candidate) happens in the worker command,
    not on the poll's thread. Deduplicated: a sweep still in flight from the
    last cycle is not queued again.
    """
    from franktheunicorn.config.models import ProjectConfig

    enabled = [
        pc
        for pc in project_configs
        if isinstance(pc, ProjectConfig) and pc.enabled and pc.fork_setup.enabled
    ]
    if not enabled:
        logger.debug("Fork setup pass: no project has fork_setup.enabled")
        return
    try:
        from franktheunicorn.security.queue import queue_fork_setup_scan

        queue_fork_setup_scan()
    except Exception:
        logger.exception("Could not queue the fork setup sweep")


#: How often the main thread asks whether a project's branch CI is due. The
#: per-project cadence is ``branch_ci.interval_minutes``; this is only how
#: often that question is asked (one indexed query per enabled project).
_BRANCH_CI_CHECK_SECONDS = 60.0
_last_branch_ci_check = float("-inf")


def _schedule_branch_ci(project_configs: Sequence[object]) -> None:
    """Queue the branch-CI sweep when a project with ``branch_ci.enabled`` is due.

    Called from the main thread's turns — the start of a cycle, between
    projects, the mid-cycle tick, the sleep between cycles — rather than once
    per cycle, because a cycle on Spark runs for hours and a broken master
    should be in the operator's inbox within ``interval_minutes``. The sweep
    itself is a bulk command, so the poll never waits on it. Never raises.
    """
    global _last_branch_ci_check
    now = time.monotonic()
    if now - _last_branch_ci_check < _BRANCH_CI_CHECK_SECONDS:
        return
    _last_branch_ci_check = now
    try:
        from franktheunicorn.config.models import ProjectConfig
        from franktheunicorn.core.models import Project
        from franktheunicorn.review.branch_ci import is_due
        from franktheunicorn.security.queue import queue_branch_ci_sweep

        due: list[str] = []
        for pc in project_configs:
            if not (isinstance(pc, ProjectConfig) and pc.enabled and pc.branch_ci.enabled):
                continue
            project = Project.objects.filter(owner=pc.owner, repo=pc.repo).first()
            if project is None or is_due(project, pc.branch_ci):
                due.append(pc.full_name)
        if not due:
            return
        if queue_branch_ci_sweep():
            logger.info("Branch CI due for %s; sweep queued", ", ".join(due))
    except Exception:
        logger.exception("Could not schedule the branch-CI sweep")


#: How often the main thread asks whether a posted CI-failure / fork-setup
#: comment should come back down (review/comment_cleanup.py). The sweep is a
#: bulk command; this is how often it is queued, and only when there is a
#: posted comment still up on an open PR.
_COMMENT_CLEANUP_SECONDS = 600.0
_last_comment_cleanup = float("-inf")


def _schedule_comment_cleanup(project_configs: Sequence[object]) -> None:
    """Queue the stale-comment sweep every few minutes when there is anything to sweep.

    From the same main-thread turns as :func:`_schedule_branch_ci`: "CI passed,
    the comment saying it failed comes down" should not wait for a cycle on
    Spark to end. Projects opt out with ``retract_stale_comment: false``; the
    sweep reads that per row. Never raises.
    """
    global _last_comment_cleanup
    now = time.monotonic()
    if now - _last_comment_cleanup < _COMMENT_CLEANUP_SECONDS:
        return
    _last_comment_cleanup = now
    try:
        from franktheunicorn.config.models import ProjectConfig

        if not any(
            isinstance(pc, ProjectConfig)
            and pc.enabled
            and (pc.ci_failure.retract_stale_comment or pc.fork_setup.retract_stale_comment)
            for pc in project_configs
        ):
            return
        from franktheunicorn.review.comment_cleanup import has_candidates
        from franktheunicorn.security.queue import queue_comment_cleanup

        if has_candidates():
            queue_comment_cleanup()
    except Exception:
        logger.exception("Could not schedule the stale-comment sweep")


def _run_shepherding_pass(
    all_prs: list[object],
    pr_to_config: Mapping[int, object],
    operator_config: OperatorConfig,
) -> None:
    """Run shepherding on operator's own PRs with new reviewer comments."""
    from django.utils import timezone

    from franktheunicorn.config.models import ProjectConfig
    from franktheunicorn.core.models import PullRequest as PullRequestModel
    from franktheunicorn.review.shepherding import (
        generate_shepherd_drafts,
    )

    for pr in all_prs:
        if not isinstance(pr, PullRequestModel):
            continue
        if not pr.is_operator_pr:
            continue

        pc = pr_to_config.get(pr.pk)
        if not isinstance(pc, ProjectConfig):
            continue

        # Shepherding is a v2 feature — run only when the project opted in.
        if not pc.shepherding_enabled:
            continue

        try:
            # Skip if already shepherded recently (within the poll interval).
            shepherd_throttle = operator_config.poll_interval_seconds or 300
            if (
                pr.last_shepherded_at
                and (timezone.now() - pr.last_shepherded_at).total_seconds() < shepherd_throttle
            ):
                continue

            # Check for new reviewer comments via the existing review count field.
            # In a full implementation, this would fetch from GitHub API.
            # For now, generate condition alerts (rebase, staleness) which
            # don't require fetching comments.
            drafts = generate_shepherd_drafts(
                pr,
                [],  # No comments fetched yet — condition alerts only.
                operator_config,
                pc,
            )

            if drafts:
                logger.info(
                    "  PR #%d: %d shepherding findings",
                    pr.number,
                    len(drafts),
                )

            pr.last_shepherded_at = timezone.now()
            pr.save(update_fields=["last_shepherded_at", "updated_at"])
        except Exception:
            logger.exception("Error in shepherding for PR #%d", pr.number)


# API path suffixes that forge clients accept on ``base_url`` and normalize
# internally. Clone URLs need the bare web host, so strip these.
_FORGE_API_SUFFIXES: tuple[str, ...] = ("/api/v1", "/api/v3", "/api/v4", "/api")


def _strip_forge_api_suffix(base_url: str) -> str:
    """Trim a known API path suffix from a forge ``base_url``.

    Mirrors the ``_normalize_base_url`` logic in the forge clients so we
    don't accidentally bake ``/api/v1`` (gitea/forgejo), ``/api/v4``
    (gitlab), or ``/api/v3`` (github enterprise) into a clone URL.
    """
    base = base_url.rstrip("/")
    for suffix in _FORGE_API_SUFFIXES:
        if base.endswith(suffix):
            return base[: -len(suffix)]
    return base


class _GitHubAPIAuth(httpx.Auth):
    """Bearer token for api.github.com only.

    The shared client also talks to JIRA, the mailing lists and Sentry, so a
    client-wide header would hand the GitHub token to every one of them.
    Anonymous, the per-PR diff fetches get 60 calls an hour, which spread the
    first Spark cycle (600+ PRs) over a day.
    """

    def __init__(self, token: str) -> None:
        self._token = token

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        if request.url.host == "api.github.com" and "authorization" not in request.headers:
            request.headers["Authorization"] = f"Bearer {self._token}"
        yield request


def _shared_http_client(operator_config: OperatorConfig | None) -> httpx.Client:
    """The cycle's shared client, authenticated to public GitHub when a token is set."""
    token = ""
    if operator_config is not None:
        token = next(
            (
                f.token
                for f in operator_config.forges
                if f.type == "github"
                and f.token
                and _strip_forge_api_suffix(f.base_url or "") in ("", "https://api.github.com")
            ),
            operator_config.github_token,
        )
    return httpx.Client(auth=_GitHubAPIAuth(token) if token else None)


def _clone_url_for_project(
    pc: object,
    operator_config: OperatorConfig | None,
) -> str:
    """Derive a clone URL override from the project's forge entry.

    Returns ``""`` when the executor's ``clone_url_template`` already
    suffices (default GitHub, or no forge info available). Returns an
    explicit URL only when the forge demands one — non-GitHub forges
    (gitlab/gitea/forgejo) and self-hosted GitHub Enterprise.

    Returning ``""`` for the common case preserves the
    ``RemoteExecutionConfig.clone_url_template`` config knob: operators
    can still set it to e.g. an SSH-style ``git@github.com:{owner}/{repo}.git``
    template and have it apply.
    """
    owner = getattr(pc, "owner", "")
    repo = getattr(pc, "repo", "")
    forge_name = getattr(pc, "forge", "") or "github"

    forge = None
    if operator_config is not None:
        for entry in operator_config.forges:
            if entry.name == forge_name:
                forge = entry
                break

    if forge is None:
        # No forge config at all — let the template default apply.
        return ""

    base = _strip_forge_api_suffix(forge.base_url or "")

    if forge.type == "github":
        # Public github at the default API URL → template default works.
        if not base or base == "https://api.github.com":
            return ""
        # GitHub Enterprise — must override.
        return f"{base}/{owner}/{repo}.git"

    # gitlab / gitea / forgejo all need the web host. Empty base_url is
    # invalid for these forges (validated upstream for gitea); fall back
    # to template default rather than emit a malformed URL.
    if not base:
        return ""
    return f"{base}/{owner}/{repo}.git"


# A 40-char hex SHA, as opposed to a ref name like ``origin/main``. The base
# ref returned by ``_resolve_base_ref`` can be either, and only a SHA needs
# fetching into the checkout — a branch ref already exists in a fresh clone.
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")

#: cat-file / rev-parse / checkout over a remote wrapper. 15s was enough for a
#: local git and not for ``sf workspace ssh``: the session spends most of that
#: opening, the query times out before git runs, and the review is skipped for
#: a base ref that was already in the clone. Local git still returns immediately.
_GIT_QUERY_TIMEOUT_SECONDS = 90


def _looks_like_sha(ref: str) -> bool:
    return bool(_SHA_RE.match(ref))


def _sha_present(executor: object, cwd: str, sha: str) -> bool:
    result = executor.run(  # type: ignore[attr-defined]
        ["git", "cat-file", "-e", sha], cwd=cwd, timeout=_GIT_QUERY_TIMEOUT_SECONDS
    )
    return result is not None and result.ok


def _ensure_base_ref_available(
    executor: object,
    cwd: str,
    base_ref: str,
    pr: PullRequest,
) -> str | None:
    """Ensure the resolved base ref is present in the checkout.

    Returns a usable base ref (possibly a fallback) or ``None`` when no base
    can be had. A branch ref is already in a fresh clone, so only a SHA base
    (the preferred path) needs fetching — via the PR's base branch when known
    (the SHA sits on it) or directly otherwise. A fetch that still doesn't
    bring the SHA falls back to ``origin/<base_branch>`` so a stale clone
    degrades to the base-branch tip rather than the wrong branch (main), which
    is the bug this exists to prevent.
    """
    if not _looks_like_sha(base_ref):
        return base_ref
    if _sha_present(executor, cwd, base_ref):
        return base_ref

    base_branch = (getattr(pr, "base_branch", "") or "").strip()
    fetch_ref = base_branch or base_ref
    fetch = executor.run(  # type: ignore[attr-defined]
        ["git", "fetch", "--quiet", "origin", fetch_ref], cwd=cwd, timeout=300
    )
    if fetch is not None and fetch.ok and _sha_present(executor, cwd, base_ref):
        return base_ref

    if base_branch:
        branch_ref = f"origin/{base_branch}"
        verify = executor.run(  # type: ignore[attr-defined]
            ["git", "rev-parse", "--verify", branch_ref],
            cwd=cwd,
            timeout=_GIT_QUERY_TIMEOUT_SECONDS,
        )
        if verify is not None and verify.ok:
            logger.warning(
                "Could not fetch PR #%d base SHA %s; falling back to %s.",
                pr.number,
                base_ref[:12],
                branch_ref,
            )
            return branch_ref

    logger.warning(
        "Could not make base ref %s available for PR #%d in %s; skipping the "
        "local review tool rather than diffing against the wrong base.",
        base_ref[:12],
        pr.number,
        cwd,
    )
    return None


def _checkout_pr_head_with_merge(
    executor: object,
    cwd: str,
    pr: PullRequest,
    base_ref: str,
) -> tuple[bool, str | None]:
    """Fetch, create a temp branch on head_sha, and merge base_ref into it.

    Returns ``(ok, temp_branch_name)``:
    - ``(False, None)``: fatal failure (fetch or checkout failed); caller should abort.
    - ``(True, branch_name)``: merge succeeded; caller must clean up via
      ``_cleanup_review_branch`` after the review tools finish.
    - ``(True, None)``: merge conflict; caller should skip the local tool and
      fall back to the GitHub diff.

    The temp branch is named ``franktheunicorn-review-{pr.number}`` to avoid
    collisions with real branches.
    """
    head_sha = (pr.head_sha or "").strip()
    if not head_sha:
        logger.debug("PR #%d has no head_sha; cannot checkout head for review.", pr.number)
        return False, None

    fetch = executor.run(  # type: ignore[attr-defined]
        ["git", "fetch", "--quiet", "origin", head_sha],
        cwd=cwd,
        timeout=300,
    )
    if fetch is None or not fetch.ok:
        # The stored head SHA can be stale — a force-pushed PR makes it
        # unreachable, and the server then answers "couldn't find remote
        # ref" even though the PR's own ref is alive. Fetch the PR ref and
        # follow it to whatever the head is now, rather than skipping the
        # whole local review for a commit nobody can fetch.
        pr_ref = f"refs/pull/{pr.number}/head"
        refetch = executor.run(  # type: ignore[attr-defined]
            ["git", "fetch", "--quiet", "origin", pr_ref],
            cwd=cwd,
            timeout=300,
        )
        recovered = False
        if refetch is not None and refetch.ok:
            resolved = executor.run(  # type: ignore[attr-defined]
                ["git", "rev-parse", "FETCH_HEAD"],
                cwd=cwd,
                timeout=_GIT_QUERY_TIMEOUT_SECONDS,
            )
            if resolved is not None and resolved.ok:
                current = resolved.stdout.strip()
                if current and current != head_sha:
                    logger.warning(
                        "PR #%d's stored head %s is unreachable (likely force-pushed); "
                        "reviewing the current head %s instead.",
                        pr.number,
                        head_sha[:12],
                        current[:12],
                    )
                    head_sha = current
                recovered = True
        if not recovered:
            logger.warning(
                "Failed to fetch PR #%d head %s in %s; review tools will be skipped.%s",
                pr.number,
                head_sha[:12],
                cwd,
                f" git said: {(fetch.stderr or fetch.stdout).strip()[:200]}" if fetch else "",
            )
            return False, None

    branch_name = f"franktheunicorn-review-{pr.number}"
    # -B (force-reset) rather than -b: a worker killed mid-review leaves the
    # branch behind, and -b would then fail every future cycle for this PR.
    checkout = executor.run(  # type: ignore[attr-defined]
        ["git", "checkout", "-B", branch_name, head_sha],
        cwd=cwd,
        timeout=30,
    )
    if checkout is None or not checkout.ok:
        logger.warning(
            "Failed to create review branch for PR #%d in %s; review tools will be skipped.",
            pr.number,
            cwd,
        )
        return False, None

    merge = executor.run(  # type: ignore[attr-defined]
        ["git", "merge", "--no-edit", "--no-ff", base_ref],
        cwd=cwd,
        timeout=120,
    )
    if merge is None or not merge.ok:
        logger.warning(
            "PR #%d: merge conflict with %s; skipping local tool, will fall back to GitHub diff.",
            pr.number,
            base_ref,
        )
        # Abort the failed merge and clean up the temp branch before returning.
        executor.run(  # type: ignore[attr-defined]
            ["git", "merge", "--abort"], cwd=cwd, timeout=_GIT_QUERY_TIMEOUT_SECONDS
        )
        executor.run(  # type: ignore[attr-defined]
            ["git", "checkout", "--detach", head_sha],
            cwd=cwd,
            timeout=_GIT_QUERY_TIMEOUT_SECONDS,
        )
        executor.run(  # type: ignore[attr-defined]
            ["git", "branch", "-D", branch_name], cwd=cwd, timeout=_GIT_QUERY_TIMEOUT_SECONDS
        )
        return True, None

    return True, branch_name


def _cleanup_review_branch(executor: object, cwd: str, temp_branch: str) -> None:
    """Detach HEAD and delete the temporary review branch created by _checkout_pr_head_with_merge."""
    executor.run(  # type: ignore[attr-defined]
        ["git", "checkout", "--detach", "HEAD"], cwd=cwd, timeout=_GIT_QUERY_TIMEOUT_SECONDS
    )
    executor.run(  # type: ignore[attr-defined]
        ["git", "branch", "-D", temp_branch], cwd=cwd, timeout=_GIT_QUERY_TIMEOUT_SECONDS
    )


def _resolve_cwd_for_tool(
    pr: PullRequest,
    remote_config: object,
    local_repo_path: Path | None,
    tool_name: str,
    clone_url: str = "",
) -> tuple[str, str, str | None] | None:
    """
    Resolve a working directory + base ref for one of the CLI review tools.

    Returns ``(cwd, base_ref, temp_branch)`` or ``None`` when no checkout
    could be prepared:
    - ``None``: fatal failure; caller should skip.
    - ``(cwd, base_ref, branch_name)``: ready to run; caller must call
      ``_cleanup_review_branch`` after the tool finishes.
    - ``(cwd, base_ref, None)``: merge conflict (local path only); caller
      should skip the local tool and fall back to GitHub diff.
    - ``(cwd, base_ref, _REMOTE)``: remote execution; no local branch was
      created and no cleanup is needed.

    For remote execution (SSH), ``temp_branch`` is the ``_REMOTE`` sentinel —
    no merge-before-diff is attempted remotely and no cleanup is needed.
    """
    from franktheunicorn.review.tool_executor import (
        LocalExecutor,
        RemoteSSHExecutor,
        make_executor,
    )

    executor = make_executor(remote_config)  # type: ignore[arg-type]

    if isinstance(executor, LocalExecutor):
        if local_repo_path is None or not local_repo_path.exists():
            logger.warning(
                "No local clone at %s for %s; %s needs one (or remote.mode: ssh). "
                "Skipping it for PR #%d.",
                local_repo_path or "(unset)",
                pr.project.full_name,
                tool_name,
                pr.number,
            )
            return None
        # Through prepare_repo, not str(local_repo_path): that is where the
        # checkout lane is applied, and this path bypassed it entirely — so the
        # isolation added for the interactive thread worked only for remote.mode
        # ssh, while local is the default. A force-run would run `git checkout -B`
        # plus a merge in the very clone the poll cycle was reading blame out of.
        # With no lane set, prepare_repo returns local_repo_path unchanged.
        prepared = executor.prepare_repo(
            pr.project.owner, pr.project.repo, local_path=local_repo_path
        )
        if prepared is None:
            logger.warning(
                "Could not prepare an isolated checkout of %s for %s; skipping it for "
                "PR #%d rather than sharing the clone the poll cycle is using.",
                local_repo_path,
                tool_name,
                pr.number,
            )
            return None
        local_repo_path = Path(prepared)
        base_ref = _resolve_base_ref(local_repo_path, pr)
        if base_ref is None:
            # Was a silent return. Usually the base branch isn't fetched in the
            # clone, which is fixable and worth saying out loud.
            logger.warning(
                "Could not resolve a base ref for PR #%d in %s; skipping %s.",
                pr.number,
                local_repo_path,
                tool_name,
            )
            return None
        # The resolved base may be the PR's exact base SHA, which is not
        # guaranteed to be in the clone yet — without fetching it both the
        # merge and `git diff base_ref HEAD` fail. Fetch (and fall back to the
        # base-branch tip) before checkout so the diff is against the PR's
        # real base, not origin/main.
        base_ref = _ensure_base_ref_available(executor, str(local_repo_path), base_ref, pr)
        if base_ref is None:
            return None
        ok, temp_branch = _checkout_pr_head_with_merge(executor, str(local_repo_path), pr, base_ref)
        if not ok:
            logger.warning(
                "Could not check out PR #%d's head onto %s in %s; skipping %s.",
                pr.number,
                base_ref,
                local_repo_path,
                tool_name,
            )
            return None
        return str(local_repo_path), base_ref, temp_branch

    # Remote execution: clone (or fetch) the repo on the remote host.
    # No merge-before-diff remotely — returns _REMOTE sentinel as temp_branch.
    if not isinstance(executor, RemoteSSHExecutor):
        logger.warning(
            "remote.mode is %r but the executor came back as %s; skipping %s. "
            "Only 'local' and 'ssh' are supported.",
            getattr(remote_config, "mode", "?"),
            type(executor).__name__,
            tool_name,
        )
        return None
    remote_cwd = executor.prepare_repo(
        pr.project.owner,
        pr.project.repo,
        clone_url=clone_url,
    )
    if remote_cwd is None:
        # The most likely reason an ssh-mode reviewer never runs, and it was
        # DEBUG-only: a bad ssh_command, an unreachable workspace, a
        # remote_workspace_dir that can't be created, or a clone that failed.
        logger.warning(
            "Could not prepare %s on the remote for %s; skipping %s for PR #%d. "
            "Check that ssh_command works from this host and that "
            "remote_workspace_dir is writable there.",
            pr.project.full_name,
            clone_url or "(no clone url — is the forge token set?)",
            tool_name,
            pr.number,
        )
        return None
    base_ref = _resolve_remote_base_ref(executor, remote_cwd, pr)
    if base_ref is None:
        logger.warning(
            "Could not resolve a base ref for PR #%d in the remote checkout %s; skipping %s.",
            pr.number,
            remote_cwd,
            tool_name,
        )
        return None
    # The resolved base may be the PR's exact base SHA, which the remote
    # checkout may not have yet — fetch it (falling back to the base-branch
    # tip) so `git diff base_ref HEAD` runs against the PR's real base.
    base_ref = _ensure_base_ref_available(executor, remote_cwd, base_ref, pr)
    if base_ref is None:
        return None
    # Remote: checkout head but don't attempt merge (no conflict tracking).
    head_sha = (pr.head_sha or "").strip()
    if not head_sha:
        # HEAD would be whatever the last PR left checked out.
        logger.warning("PR #%d has no head SHA recorded; skipping %s.", pr.number, tool_name)
        return None
    fetch = executor.run(
        ["git", "fetch", "--quiet", "origin", head_sha], cwd=remote_cwd, timeout=300
    )
    if fetch is None or not fetch.ok:
        logger.warning(
            "Failed to fetch PR #%d head in remote %s; skipping %s.",
            pr.number,
            remote_cwd,
            tool_name,
        )
        return None
    checkout = executor.run(
        ["git", "checkout", "--quiet", "--detach", head_sha],
        cwd=remote_cwd,
        timeout=_GIT_QUERY_TIMEOUT_SECONDS,
    )
    if checkout is None or not checkout.ok:
        logger.warning(
            "Failed to checkout PR #%d head in remote %s; skipping %s.",
            pr.number,
            remote_cwd,
            tool_name,
        )
        return None
    # GitHub's base.sha is the base-branch tip, not the fork point. Diffing the
    # unmerged head against it adds every base commit since the PR branched,
    # reversed, as if the PR had made them.
    merge_base = executor.run(
        ["git", "merge-base", base_ref, "HEAD"], cwd=remote_cwd, timeout=_GIT_QUERY_TIMEOUT_SECONDS
    )
    fork_point = (merge_base.stdout or "").strip() if merge_base is not None else ""
    if merge_base is None or not merge_base.ok or not _looks_like_sha(fork_point):
        logger.warning(
            "No merge-base between %s and PR #%d's head in %s; skipping %s.",
            base_ref,
            pr.number,
            remote_cwd,
            tool_name,
        )
        return None
    return remote_cwd, fork_point, _REMOTE


def _handle_merge_conflict(
    pr: PullRequest,
    project_config: ProjectConfig | None,
    operator_config: OperatorConfig | None,
    diff_http: httpx.Client | None,
) -> None:
    """Mark a PR non-mergeable and ensure the rebase-needed draft exists.

    The main pipeline in ``process_pr`` has already run the GitHub-diff
    review for this PR, so no fallback re-review happens here — re-running
    ``draft_review`` per conflicting CLI tool duplicated every LLM finding
    (and its cost) once per tool.
    """
    from franktheunicorn.review.drafter import ensure_conflict_draft

    if pr.mergeable is not False:
        pr.mergeable = False
        pr.save(update_fields=["mergeable", "updated_at"])
    try:
        ensure_conflict_draft(pr)
    except Exception:
        logger.exception("Failed to create conflict draft for PR #%d", pr.number)


def _run_review_tool_for_pr(
    pr: PullRequest,
    tool_name: str,
    remote_config: object,
    repo_path: Path | None,
    clone_url: str,
    project_config: ProjectConfig | None,
    operator_config: OperatorConfig | None,
    diff_http: httpx.Client | None,
    run_review: Callable[..., Sequence[_ReviewToolFinding]],
    create_drafts: Callable[..., list[ReviewDraft]],
    tool_config: object,
    can_review: Callable[[], bool] | None = None,
) -> str:
    """Shared scaffold for all CLI review tool runners. Never raises.

    Resolves a working directory, handles merge conflicts and remote execution,
    calls ``run_review``, converts findings to drafts, and cleans up the temp
    branch on exit.

    Returns a one-line outcome for the caller's own log. The force-run
    WorkerCommand log is assembled from the caller's lines, and without a
    returned outcome the per-reviewer result lived only in the worker log —
    so there a skipped reviewer read exactly like a clean one.
    """
    from franktheunicorn.review.agent_cli import (
        AgentCLIRateLimitError,
        AgentCLIRunError,
        AgentCLIUsageLimitError,
    )
    from franktheunicorn.review.tool_executor import make_executor

    mode = getattr(remote_config, "mode", "local")
    source = getattr(tool_config, "name", "") or tool_name.split()[0].lower()
    resolved = _resolve_cwd_for_tool(pr, remote_config, repo_path, tool_name, clone_url=clone_url)
    if resolved is None:
        record_agent_run(pr, source, status="no-checkout")
        # Was a bare `return`. Every reason _resolve_cwd_for_tool declines is
        # logged at DEBUG in there, so a configured reviewer that never got a
        # checkout produced no INFO output at all — which is what "claude_cli
        # doesn't seem to be getting fired" looks like from the outside.
        logger.warning(
            "%s did not run for PR #%d: no usable checkout (remote.mode=%s). "
            "Re-run with --debug for the specific step that failed.",
            tool_name,
            pr.number,
            mode,
        )
        return f"did not run: no usable checkout (remote.mode={mode})"
    cwd, base_ref, temp_branch = resolved

    if temp_branch is None:
        logger.info(
            "%s skipped for PR #%d: the PR does not merge cleanly onto %s.",
            tool_name,
            pr.number,
            base_ref,
        )
        # Recorded like every other outcome: the template has rendered a
        # "merge conflict" chip since the agent_runs table existed, and until
        # now no path ever wrote the status it keys on.
        record_agent_run(pr, source, status="merge-conflict")
        _handle_merge_conflict(pr, project_config, operator_config, diff_http)
        return f"skipped: does not merge cleanly onto {base_ref}"

    executor = make_executor(remote_config)  # type: ignore[arg-type]
    real_branch: str | None = None if temp_branch == _REMOTE else temp_branch
    try:
        if can_review is not None and not can_review():
            return "skipped: upstream PR state does not permit review"
        findings = run_review(cwd, base_ref, tool_config, executor=executor)
        # Outside the `if findings:` — a reviewer that ran and found nothing used
        # to log nothing, so "it worked and the PR is clean" and "it never ran"
        # were the same empty log.
        drafts = (
            create_drafts(pr, findings, pr.project, diff_source="local_git_merged")
            if findings
            else []
        )
        logger.info(
            "  PR #%d: %s produced %d finding(s) → %d draft(s)",
            pr.number,
            tool_name,
            len(findings),
            len(drafts),
        )
        # Recorded on the success path *and* the failure path below, because "it
        # had a turn and found nothing" and "it never got a turn" are exactly the
        # two states the rescan has to tell apart.
        record_agent_run(pr, source, status="ok", findings=len(findings))
        return f"{len(findings)} finding(s) → {len(drafts)} draft(s)"
    except AgentCLIUsageLimitError as exc:
        # Not recorded: a run recorded as failed is never retried, and this one
        # should be once the usage comes back.
        return f"paused — {exc}"
    except AgentCLIRateLimitError as exc:
        # Not recorded either, for the same reason: the gateway said "not now",
        # not "never". The agent threads cool the PR and come back to it.
        return f"rate-limited — {exc}"
    except AgentCLIRunError as exc:
        # Already logged with the detail where it happened; no traceback needed.
        record_agent_run(pr, source, status="failed")
        return f"failed — {exc}"
    except Exception:
        logger.exception("%s failed for PR #%d; continuing.", tool_name, pr.number)
        record_agent_run(pr, source, status="failed")
        return "failed — traceback in the worker log"
    finally:
        if real_branch is not None:
            _cleanup_review_branch(executor, cwd, real_branch)


def _run_coderabbit_for_pr(
    pr: PullRequest,
    cr_config: CodeRabbitConfig,
    repo_path: Path | None,
    clone_url: str = "",
    project_config: ProjectConfig | None = None,
    operator_config: OperatorConfig | None = None,
    diff_http: httpx.Client | None = None,
    can_review: Callable[[], bool] | None = None,
) -> str:
    """Run CodeRabbit CLI review for a single PR. Never raises."""
    from franktheunicorn.review.coderabbit import (
        create_drafts_from_coderabbit,
        run_coderabbit_review,
    )

    return _run_review_tool_for_pr(
        pr,
        "CodeRabbit",
        cr_config.remote,
        repo_path,
        clone_url,
        project_config,
        operator_config,
        diff_http,
        run_review=run_coderabbit_review,
        create_drafts=create_drafts_from_coderabbit,
        can_review=can_review,
        tool_config=cr_config,
    )


def _run_agent_cli_for_pr(
    pr: PullRequest,
    reviewer: AgentCLIReviewerConfig,
    repo_path: Path | None,
    clone_url: str = "",
    project_config: ProjectConfig | None = None,
    operator_config: OperatorConfig | None = None,
    diff_http: httpx.Client | None = None,
    prior_comments: list[PriorComment] | None = None,
    can_review: Callable[[], bool] | None = None,
) -> str:
    """Run one agent-CLI reviewer (claude/codex/pi/...) for a PR. Never raises.

    Drafts are attributed to the reviewer's ``name`` and deduped across
    agents when ``reviewer.deduplicate`` is set, so overlapping findings from
    several agents merge attribution instead of spamming the PR N times.
    """
    from functools import partial

    # Magpie skill text rides the agent prompt as text (the confinement guard
    # moves the checkout's .claude aside, so skills can't reach the agent as
    # files). Gated by the project's magpie_skills_enabled flag.
    from franktheunicorn.magpie.skills import skills_block
    from franktheunicorn.review.agent_cli import (
        create_drafts_from_agent_cli,
        run_agent_cli_review,
    )

    # Project voice on every focus. It used to ride only the security branch,
    # so a general cursor-agent review of Spark never saw the release-branch
    # guidance the prompt says is authoritative.
    from franktheunicorn.review.prior_comments import format_prior_comments
    from franktheunicorn.scoring.areas import format_matches_for_prompt, match_pr_areas

    magpie_enabled = project_config.magpie_skills_enabled if project_config else True
    review_kwargs: dict[str, Any] = {
        "review_guidance": project_config.review_guidance if project_config else "",
        "review_areas_of_interest": (project_config.area_descriptors() if project_config else []),
        # Which of those this PR is known to touch, so the agent starts there.
        "matched_areas": format_matches_for_prompt(match_pr_areas(pr, project_config)),
        "prior_comments": format_prior_comments(prior_comments or []),
        "magpie_skills": skills_block(
            inject_into="security" if reviewer.review_focus == "security" else "review",
            enabled=magpie_enabled,
        ),
    }
    if reviewer.review_focus == "security":
        # Resolved here rather than in run_agent_cli_review because the
        # review-tool scaffold's run_review signature has no project config —
        # and here is where the PR's project is known. Same resolver and
        # precedence as security-report triage, so the two never disagree
        # about what the project calls trusted.
        from franktheunicorn.security.triage import resolve_security_model

        security_model = resolve_security_model(project_config)
        if not security_model:
            # Per-PR detail stays at DEBUG (INFO per PR is ~900 lines a cycle
            # on Spark). The prompt itself carries an explicit "not documented"
            # section, so the review still runs — just without a stance to
            # check findings against.
            logger.debug(
                "%s is a security-focused reviewer but %s/%s has no resolvable "
                "security_model; the review runs without one.",
                reviewer.name,
                project_config.owner if project_config else "?",
                project_config.repo if project_config else "?",
            )
        review_kwargs["security_model"] = security_model
    run_review = partial(run_agent_cli_review, **review_kwargs)

    create_drafts = partial(
        create_drafts_from_agent_cli,
        source=reviewer.name,
        deduplicate=reviewer.deduplicate,
        prior_comments=prior_comments,
        operator=operator_config.github_username if operator_config else "",
    )

    return _run_review_tool_for_pr(
        pr,
        f"{reviewer.name} agent CLI",
        reviewer.remote,
        repo_path,
        clone_url,
        project_config,
        operator_config,
        diff_http,
        run_review=run_review,
        create_drafts=create_drafts,
        can_review=can_review,
        tool_config=reviewer,
    )


def _run_snowflake_for_pr(
    pr: PullRequest,
    snowflake_config: SnowflakeReviewConfig,
    repo_path: Path | None,
    clone_url: str = "",
    project_config: ProjectConfig | None = None,
    operator_config: OperatorConfig | None = None,
    diff_http: httpx.Client | None = None,
    can_review: Callable[[], bool] | None = None,
) -> str:
    """Run the Snowflake code review CLI for a single PR. Never raises."""
    from franktheunicorn.review.snowflake_review import (
        create_drafts_from_snowflake,
        run_snowflake_review,
    )

    return _run_review_tool_for_pr(
        pr,
        "Snowflake review",
        snowflake_config.remote,
        repo_path,
        clone_url,
        project_config,
        operator_config,
        diff_http,
        run_review=run_snowflake_review,
        create_drafts=create_drafts_from_snowflake,
        can_review=can_review,
        tool_config=snowflake_config,
    )


def _resolve_remote_base_ref(
    executor: object,
    remote_cwd: str,
    pr: PullRequest,
) -> str | None:
    """Mirror of ``_resolve_base_ref`` for a remote checkout (over SSH).

    Prefers ``pr.base_sha`` (the PR's exact base, fetched by the caller) and
    then ``origin/<pr.base_branch>`` before falling back to main/master —
    see ``_resolve_base_ref`` for why the fallback to main is wrong for any
    PR whose base isn't main. A PR with a known ``base_branch`` whose ref
    isn't in the remote checkout does NOT fall through to main; we skip.
    """
    from franktheunicorn.review.tool_executor import RemoteSSHExecutor

    if not isinstance(executor, RemoteSSHExecutor):
        return None

    base_sha = (pr.base_sha or "").strip()
    if base_sha:
        return base_sha

    base_branch = (getattr(pr, "base_branch", "") or "").strip()
    if base_branch:
        candidate = f"origin/{base_branch}"
        result = executor.run(
            ["git", "rev-parse", "--verify", candidate],
            cwd=remote_cwd,
            timeout=_GIT_QUERY_TIMEOUT_SECONDS,
        )
        if result is not None and result.ok:
            return candidate
        logger.warning(
            "PR #%d base branch %s not present in %s after fetch; skipping the "
            "remote review tool rather than diffing against the wrong base.",
            pr.number,
            base_branch,
            remote_cwd,
        )
        return None

    for candidate in ("origin/main", "origin/master"):
        result = executor.run(
            ["git", "rev-parse", "--verify", candidate],
            cwd=remote_cwd,
            timeout=_GIT_QUERY_TIMEOUT_SECONDS,
        )
        if result is not None and result.ok:
            return candidate

    logger.debug(
        "Could not determine remote base ref for PR #%d in %s; skipping.",
        pr.number,
        remote_cwd,
    )
    return None


def _resolve_base_ref(repo_path: Path, pr: PullRequest) -> str | None:
    """Determine the diff/merge base ref for a PR's local review checkout.

    Priority:

    1. ``pr.base_sha`` — the exact base GitHub reports for the PR. Diffing
       against it gives the PR's actual diff (what GitHub shows). Without
       this we diffed against ``origin/main``, which for a PR targeting a
       non-main branch (a release branch like ``branch-4.0``, or a feature
       branch) includes every commit on that branch that isn't on main —
       i.e. code that is not in the PR. The SHA is fetched into the checkout
       by the caller, so it need not be present yet.
    2. ``origin/<pr.base_branch>`` — the PR's actual base-branch tip, when
       base_sha is unknown but the branch is. Approximates the PR diff
       against the current tip rather than the exact base.
    3. ``origin/main`` / ``origin/master`` — last resort, ONLY for PRs with
       no base info recorded (pre-migration rows). A PR with a known
       ``base_branch`` whose ref isn't in the clone does NOT fall through
       here — that would diff a branch-4.0 PR against main. The repo manager
       already ran ``git fetch origin`` (all branches), so a missing
       ``origin/<base_branch>`` after that means the branch is gone, and we
       skip rather than guess.

    Returns ``None`` (and logs) when no base can be determined.
    """
    import subprocess

    base_sha = (pr.base_sha or "").strip()
    if base_sha:
        return base_sha

    base_branch = (getattr(pr, "base_branch", "") or "").strip()
    if base_branch:
        candidate = f"origin/{base_branch}"
        result = subprocess.run(
            ["git", "rev-parse", "--verify", candidate],
            capture_output=True,
            text=True,
            cwd=str(repo_path),
        )
        if result.returncode == 0:
            return candidate
        logger.warning(
            "PR #%d base branch %s not present in %s after fetch; skipping the "
            "local review tool rather than diffing against the wrong base.",
            pr.number,
            base_branch,
            repo_path,
        )
        return None

    for candidate in ("origin/main", "origin/master"):
        result = subprocess.run(
            ["git", "rev-parse", "--verify", candidate],
            capture_output=True,
            text=True,
            cwd=str(repo_path),
        )
        if result.returncode == 0:
            return candidate

    logger.debug(
        "Could not determine base ref for PR #%d in %s; skipping.",
        pr.number,
        repo_path,
    )
    return None


_last_security_email_poll: float = 0.0


def _poll_security_emails(operator_config: OperatorConfig) -> None:
    """Read the security inbox (read-only) and record what was examined.

    This never marks messages seen and never sends anything. For every email
    it opens it writes an ``EmailScanRecord`` (visible on the dashboard's
    "Email Activity" page), and turns the ones that pass the security filter
    into ``SecurityReport`` drafts. Auto-triage, when enabled, only drafts an
    assessment — no reply is ever sent. If the operator opts in via
    ``ingested_tag``, messages that became reports are tagged in the mailbox
    (Gmail label / IMAP keyword) — the one mailbox write, and still never
    ``\\Seen``.
    """
    global _last_security_email_poll

    if not operator_config.security_triage.enabled:
        return
    if not operator_config.security_triage.email.enabled:
        return

    # Respect the configured poll interval.
    now = time.monotonic()
    interval = operator_config.security_triage.email.poll_interval_seconds
    if now - _last_security_email_poll < interval:
        return

    try:
        from datetime import timedelta

        from django.utils import timezone

        from franktheunicorn.core.models import EmailScanRecord, SecurityReport
        from franktheunicorn.data_access.email_inbox.fetcher import fetch_security_emails

        # Dedup against message-ids we've already recorded (last 180 days of
        # scan records + all ingested reports). Read-only means we can't rely
        # on the \Seen flag, so we track this ourselves.
        cutoff = timezone.now() - timedelta(days=180)
        seen_ids = set(
            EmailScanRecord.objects.filter(scanned_at__gte=cutoff)
            .exclude(message_id="")
            .values_list("message_id", flat=True)
        )
        # Any source, not just "email". The zip importer's headline case is an
        # inbox export, and it stores email_message_id on source="zip" rows — so
        # filtering by source meant every message in an imported archive was still
        # unseen: re-downloaded on the next poll and given a fresh EmailScanRecord
        # each cycle. No duplicate report (the per-message check isn't
        # source-filtered), just a wasted IMAP pass and a spurious audit row per
        # message, for as long as the archive's messages stay in the mailbox.
        seen_ids.update(
            SecurityReport.objects.exclude(email_message_id="").values_list(
                "email_message_id", flat=True
            )
        )

        fetch = fetch_security_emails(operator_config.security_triage.email, seen_ids)

        from franktheunicorn.security.intake import record_injection_hits

        ingested = 0
        ingested_message_ids: list[str] = []
        for msg in fetch.examined:
            is_dup = bool(
                msg.message_id
                and SecurityReport.objects.filter(email_message_id=msg.message_id).exists()
            )

            report = None
            if msg.is_security_report and not is_dup:
                report = SecurityReport.objects.create(
                    raw_text=msg.body,
                    title=msg.subject,
                    reporter_name=msg.from_name,
                    reporter_email=msg.from_email,
                    source="email",
                    email_message_id=msg.message_id,
                    email_received_at=msg.received_at,
                    relay_kind=msg.relay_kind,
                    reporter_credit=msg.reporter_credit,
                    credit_kind=msg.credit_kind,
                    attachments=msg.attachment_rows(),
                )
                record_injection_hits(report)
                ingested += 1
                if msg.message_id:
                    ingested_message_ids.append(msg.message_id)
                logger.info(
                    "[email-scan] ingested security report from %s: %s",
                    msg.from_email or "unknown",
                    msg.subject,
                )

            if report is not None:
                action = "ingested"
            elif is_dup:
                action = "skipped_duplicate"
            else:
                action = "skipped_not_security"

            # Visible audit row for *every* message we read.
            EmailScanRecord.objects.create(
                folder=operator_config.security_triage.email.folder,
                message_id=msg.message_id,
                subject=msg.subject,
                from_name=msg.from_name,
                from_email=msg.from_email,
                is_forwarded=msg.is_forwarded,
                matched_keywords=list(msg.matched_keywords),
                classified_security=msg.is_security_report,
                action=action,
                security_report=report,
            )

            # Auto-triage only drafts an assessment; it sends nothing. Queue it
            # like every other door: running it inline here blocked the poll
            # cycle on an NVD lookup plus two LLM calls per report, skipped the
            # in-flight dedup (so a later operator click ran the whole thing
            # again), and hardcoded project_config=None — the command handler
            # resolves the report's project config, including its security
            # model.
            if report is not None:
                try:
                    from franktheunicorn.security.queue import queue_triage_if_enabled

                    # Shared gate rather than an inline auto_triage check, so
                    # every ingest door reads the same two settings the same way.
                    # (security_triage.enabled is already guaranteed here by the
                    # early return at the top of this function.)
                    if queue_triage_if_enabled(report, operator_config):
                        logger.info("[email-scan] queued auto-triage for report #%d", report.pk)
                except Exception:
                    logger.exception("Could not queue auto-triage for email report %d", report.pk)

        # Opt-in: mark ingested messages in the mailbox itself (Gmail label /
        # IMAP keyword) so the operator's inbox shows what frank picked up.
        # Best-effort — the reports are already ingested; a tagging failure
        # must never fail the poll.
        if ingested_message_ids and operator_config.security_triage.email.ingested_tag:
            try:
                from franktheunicorn.data_access.email_inbox.fetcher import tag_ingested_messages

                tag_ingested_messages(operator_config.security_triage.email, ingested_message_ids)
            except Exception:
                logger.exception("Error tagging ingested security emails")

        logger.info(
            "[email-scan] poll complete: %d examined, %d ingested, %d already scanned",
            len(fetch.examined),
            ingested,
            fetch.already_scanned,
        )
        # Only update timestamp after a successful poll so errors retry sooner.
        _last_security_email_poll = now
    except Exception:
        logger.exception("Error polling security emails")


def _schedule_introduced_scans(operator_config: OperatorConfig) -> None:
    """Queue the introduced-CVE scan for each project whose cadence is due.

    One SELECT per project to read its last :class:`IntroducedScanRun` against
    the configured cadence — cheap, no agent work here. The scan itself is the
    expensive part and goes through the worker queue at bulk priority, so a due
    project doesn't block the cycle. A project with the feature off, or one
    whose cadence hasn't elapsed, is skipped silently.
    """
    from django.conf import settings

    from franktheunicorn.config.loader import load_project_configs
    from franktheunicorn.core.models import Project
    from franktheunicorn.security.introduced_scan import is_due
    from franktheunicorn.security.queue import queue_introduced_scan

    try:
        for pc in load_project_configs(getattr(settings, "FRANK_PROJECTS_DIR", "")):
            if not pc.enabled or not pc.introduced_scan.enabled:
                continue
            project, _created = Project.objects.get_or_create(
                owner=pc.owner,
                repo=pc.repo,
                defaults={"review_context": pc.review_context or ""},
            )
            if not project.enabled:
                continue
            if is_due(project, pc.introduced_scan) and queue_introduced_scan(project):
                logger.info(
                    "Queued introduced-CVE scan for %s (cadence %s, due)",
                    project.full_name,
                    pc.introduced_scan.cadence,
                )
    except Exception:
        logger.exception("Error scheduling introduced-CVE scans")


def _schedule_variant_scans(operator_config: OperatorConfig) -> None:
    """Queue the variant-analysis scan for each project whose cadence is due.

    Same shape as :func:`_schedule_introduced_scans`: one SELECT per project,
    bulk priority. A project with the feature off or whose cadence hasn't
    elapsed is skipped silently.
    """
    from django.conf import settings

    from franktheunicorn.config.loader import load_project_configs
    from franktheunicorn.core.models import Project
    from franktheunicorn.security.queue import queue_variant_scan
    from franktheunicorn.security.variant_scan import is_due

    try:
        for pc in load_project_configs(getattr(settings, "FRANK_PROJECTS_DIR", "")):
            if not pc.enabled or not pc.variant_scan.enabled:
                continue
            project, _created = Project.objects.get_or_create(
                owner=pc.owner,
                repo=pc.repo,
                defaults={"review_context": pc.review_context or ""},
            )
            if not project.enabled:
                continue
            if is_due(project, pc.variant_scan) and queue_variant_scan(project):
                logger.info(
                    "Queued variant-analysis scan for %s (cadence %s, due)",
                    project.full_name,
                    pc.variant_scan.cadence,
                )
    except Exception:
        logger.exception("Error scheduling variant-analysis scans")


def _fetch_dependency_changelogs_for_cycle(
    prs: list[object],
    project_configs_by_pr: Mapping[int, object],
    diff_fetcher: DiffFetcher,
    http_client: httpx.Client,
    rate_limiter: object | None = None,
) -> None:
    """Fetch dependency changelogs for all PRs in a cycle that touch dependency files."""
    from franktheunicorn.config.models import ProjectConfig
    from franktheunicorn.core.models import PullRequest as PullRequestModel
    from franktheunicorn.data_access.dependencies.registry import is_dependency_file

    # Filter to PRs that need changelog fetching
    eligible: list[tuple[PullRequestModel, ProjectConfig]] = []
    for pr in prs:
        if not isinstance(pr, PullRequestModel):
            continue
        pc = project_configs_by_pr.get(pr.pk)
        if not isinstance(pc, ProjectConfig):
            continue
        changed_files: list[str] = pr.changed_files or []
        if not any(is_dependency_file(f) for f in changed_files):
            continue
        if pr.dependency_changes.exists():
            continue
        eligible.append((pr, pc))

    if not eligible:
        return

    try:
        from franktheunicorn.data_access.dependencies.service import (
            detect_and_fetch_changelogs,
        )

        for pr, pc in eligible:
            try:
                diff = diff_fetcher.fetch(pc.owner, pc.repo, pr.number)
                detect_and_fetch_changelogs(pr, diff, http_client, rate_limiter=rate_limiter)  # type: ignore[arg-type]
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 406:
                    logger.exception("Error fetching dependency changelogs for PR #%d", pr.number)
                    continue
                # GitHub's diff endpoint answers 406 for a diff over its size
                # limit (Spark PR 58302: 31K added lines). Not an error, and a
                # traceback every cycle for it buried the real ones.
                logger.info(
                    "PR #%d: diff too large for GitHub to serve; dependency changelogs skipped.",
                    pr.number,
                )
            except Exception:
                logger.exception(
                    "Error fetching dependency changelogs for PR #%d",
                    pr.number,
                )
    except Exception:
        logger.exception("Error in dependency changelog processing")


if __name__ == "__main__":
    run_worker(sys.argv[1:])
