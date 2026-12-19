"""Tests for the agent-CLI reviewers: config, resolution, and the SSH path.

Written because a real config —

    agent_cli_reviewers:
      - name: "claude"
        enabled: true
        cli_path: claude
        model: "sonnet"
        model_flag: "--model"
        prompt_mode: "flag"
        prompt_arg: "-p"
        remote:
          mode: ssh
          ssh_command: ["sf", "workspace", "ssh"]
          remote_workspace_dir: ~/.frank-remote

— appeared not to fire, and there was no way to tell from a log whether it had.
Every silent exit on that path is now a log line, and these lock that in: the
config surviving load in both the promoted and the explicit shape, the reviewer
resolving, the argv coming out right, and each failure mode saying so.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from franktheunicorn.config.models import (
    AgentCLIReviewerConfig,
    OperatorConfig,
    ProjectConfig,
    RemoteExecutionConfig,
)
from franktheunicorn.core.models import PullRequest
from franktheunicorn.review.agent_cli import (
    AgentCLIRunError,
    AgentCLIUsageLimitError,
    run_agent_cli_review,
)
from franktheunicorn.review.tool_executor import ExecResult, RemoteSSHExecutor
from franktheunicorn.worker.runner import (
    _check_agent_cli_reviewers,
    _run_agent_cli_for_pr,
    expected_review_sources,
    resolve_agent_cli_reviewers,
)

SSH_YAML = """\
github_username: holdenk
github_token: "x"
agent_cli_reviewers:
  - name: "claude"
    enabled: true
    cli_path: claude
    model: "sonnet"
    model_flag: "--model"
    prompt_mode: "flag"
    prompt_arg: "-p"
    remote:
      mode: ssh
      ssh_command: ["sf", "workspace", "ssh"]
      remote_workspace_dir: ~/.frank-remote
"""

PROMOTED_YAML = """\
github_username: holdenk
github_token: "x"
claude_cli:
  enabled: true
  cli_path: claude
  remote:
    mode: ssh
    ssh_command: ["sf", "workspace", "ssh"]
    remote_workspace_dir: ~/.frank-remote
"""


def _load(tmp_path: Path, text: str) -> OperatorConfig:
    from franktheunicorn.config.loader import load_operator_config

    path = tmp_path / "operator.yaml"
    path.write_text(text)
    return load_operator_config(path)


def _ssh_reviewer(**overrides: Any) -> AgentCLIReviewerConfig:
    fields: dict[str, Any] = {
        "name": "claude",
        "enabled": True,
        "cli_path": "claude",
        "model": "sonnet",
        "model_flag": "--model",
        "prompt_mode": "flag",
        "prompt_arg": "-p",
        "remote": RemoteExecutionConfig(
            mode="ssh",
            ssh_command=["sf", "workspace", "ssh"],
            remote_workspace_dir="~/.frank-remote",
        ),
    }
    fields.update(overrides)
    return AgentCLIReviewerConfig(**fields)


class TestConfigReachesTheReviewer:
    """Both spellings have to survive the loader with the remote block intact."""

    def test_the_explicit_list_form_resolves(self, tmp_path: Path) -> None:
        oc = _load(tmp_path, SSH_YAML)

        names = [rc.name for rc in resolve_agent_cli_reviewers(oc)]

        assert "claude" in names

    def test_the_explicit_list_form_keeps_its_remote_block(self, tmp_path: Path) -> None:
        oc = _load(tmp_path, SSH_YAML)

        claude = next(rc for rc in oc.agent_cli_reviewers if rc.name == "claude")

        assert claude.remote.mode == "ssh"
        assert claude.remote.ssh_command == ["sf", "workspace", "ssh"]
        assert claude.remote.remote_workspace_dir == "~/.frank-remote"
        assert claude.model == "sonnet"

    def test_the_promoted_root_level_form_resolves_too(self, tmp_path: Path) -> None:
        """operator.yaml documents the top-level ``claude_cli:`` block as still
        accepted and promoted into the registry."""
        oc = _load(tmp_path, PROMOTED_YAML)

        claude = next(rc for rc in oc.agent_cli_reviewers if rc.name == "claude")

        assert claude.enabled is True
        assert claude.remote.mode == "ssh"
        assert claude.remote.ssh_command == ["sf", "workspace", "ssh"]
        assert "claude" in [rc.name for rc in resolve_agent_cli_reviewers(oc)]

    def test_promotion_does_not_leave_a_duplicate_claude(self, tmp_path: Path) -> None:
        """Two entries would run the reviewer twice per PR."""
        oc = _load(tmp_path, PROMOTED_YAML)

        assert [rc.name for rc in oc.agent_cli_reviewers].count("claude") == 1

    def test_an_ssh_reviewer_is_enabled_without_a_local_binary(self) -> None:
        """The binary lives on the remote, so PATH here says nothing."""
        oc = OperatorConfig(
            agent_cli_reviewers=[_ssh_reviewer(cli_path="definitely-not-installed")]
        )

        # Membership, not equality: OperatorConfig seeds the built-in codex/pi
        # entries, and whether those resolve depends on this box's PATH.
        assert "claude" in [rc.name for rc in resolve_agent_cli_reviewers(oc)]


class TestInvocation:
    """The argv the YAML actually produces."""

    def test_the_model_flag_and_prompt_flag_are_both_used(self) -> None:
        rc = _ssh_reviewer()

        argv = list(rc.cli_argv) + rc.build_invocation("REVIEW THIS")

        assert argv[0] == "claude"
        assert "--model" in argv
        assert argv[argv.index("--model") + 1] == "sonnet"
        assert "-p" in argv
        assert argv[-1] == "REVIEW THIS"

    def test_the_command_is_logged_before_it_runs(self, caplog: Any) -> None:
        """Otherwise there is no way to tell a misassembled argv from a
        reviewer that never ran — both produce zero findings."""
        executor = MagicMock()
        executor.run.side_effect = [
            ExecResult(returncode=0, stdout="diff --git a/x b/x\n+y\n", stderr=""),
            ExecResult(returncode=0, stdout="Review completed", stderr=""),
        ]

        with caplog.at_level(logging.INFO):
            run_agent_cli_review("/w", "base", _ssh_reviewer(), executor=executor)

        assert any("running claude" in r.getMessage() for r in caplog.records)


class TestFailuresAreLogged:
    """Each of these used to return [] with nothing at INFO or above."""

    def test_a_dead_executor_is_an_error_not_a_silence(self, caplog: Any) -> None:
        """`run` returning None is "the ssh_command did not come back"."""
        executor = MagicMock()
        executor.run.side_effect = [
            ExecResult(returncode=0, stdout="diff --git a/x b/x\n+y\n", stderr=""),
            None,
        ]

        with caplog.at_level(logging.INFO), pytest.raises(AgentCLIRunError):
            run_agent_cli_review("/w", "base", _ssh_reviewer(), executor=executor)

        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert errors, "a reviewer that could not be reached must say so"
        assert "ssh_command" in errors[0].getMessage()

    def test_a_failed_git_diff_warns(self, caplog: Any) -> None:
        executor = MagicMock()
        executor.run.return_value = ExecResult(returncode=128, stdout="", stderr="bad revision")

        with caplog.at_level(logging.INFO), pytest.raises(AgentCLIRunError):
            run_agent_cli_review("/w", "base", _ssh_reviewer(), executor=executor)

        assert any(r.levelno >= logging.WARNING for r in caplog.records)
        assert "bad revision" in caplog.text

    def test_an_empty_diff_says_so_at_info(self, caplog: Any) -> None:
        """The checkout not having the PR head fetched looks exactly like a
        reviewer that never fired."""
        executor = MagicMock()
        executor.run.return_value = ExecResult(returncode=0, stdout="   \n", stderr="")

        with caplog.at_level(logging.INFO):
            findings = run_agent_cli_review("/w", "base", _ssh_reviewer(), executor=executor)

        assert findings == []
        assert "no diff between" in caplog.text

    def test_a_clean_review_is_distinguishable_from_no_review(self, caplog: Any) -> None:
        executor = MagicMock()
        executor.run.side_effect = [
            ExecResult(returncode=0, stdout="diff --git a/x b/x\n+y\n", stderr=""),
            ExecResult(returncode=0, stdout="Review completed", stderr=""),
        ]

        with caplog.at_level(logging.INFO):
            findings = run_agent_cli_review("/w", "base", _ssh_reviewer(), executor=executor)

        assert findings == []
        assert "returned no findings" in caplog.text

    def test_a_nonzero_exit_reports_stderr(self, caplog: Any) -> None:
        executor = MagicMock()
        executor.run.side_effect = [
            ExecResult(returncode=0, stdout="diff --git a/x b/x\n+y\n", stderr=""),
            ExecResult(returncode=127, stdout="", stderr="claude: command not found"),
        ]

        with caplog.at_level(logging.INFO), pytest.raises(AgentCLIRunError):
            run_agent_cli_review("/w", "base", _ssh_reviewer(), executor=executor)

        assert "command not found" in caplog.text


@pytest.mark.django_db
class TestNoCheckoutIsLoud:
    """`_run_review_tool_for_pr` used to `return` with no log when no checkout
    could be prepared, which is the commonest way an ssh reviewer goes missing."""

    def test_a_failed_remote_prepare_warns(self, db_pr: PullRequest, caplog: Any) -> None:
        with (
            patch.object(RemoteSSHExecutor, "prepare_repo", return_value=None),
            caplog.at_level(logging.INFO),
        ):
            _run_agent_cli_for_pr(
                db_pr,
                _ssh_reviewer(),
                repo_path=None,
                clone_url="https://example.com/a/b.git",
                project_config=ProjectConfig(owner="apache", repo="spark"),
            )

        warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert warnings, "a reviewer that got no checkout must say so"
        assert "did not run" in caplog.text or "Could not prepare" in caplog.text

    def test_zero_findings_is_still_reported(self, db_pr: PullRequest, caplog: Any) -> None:
        """ "It ran and the PR is clean" and "it never ran" were the same
        empty log."""
        db_pr.head_sha = "a" * 40
        db_pr.save()

        with (
            patch.object(RemoteSSHExecutor, "prepare_repo", return_value="/remote/spark"),
            patch(
                "franktheunicorn.worker.runner._resolve_remote_base_ref",
                return_value="origin/master",
            ),
            patch.object(
                RemoteSSHExecutor,
                "run",
                return_value=ExecResult(returncode=0, stdout="b" * 40, stderr=""),
            ),
            patch(
                "franktheunicorn.review.agent_cli.run_agent_cli_review",
                return_value=[],
            ),
            caplog.at_level(logging.INFO),
        ):
            _run_agent_cli_for_pr(
                db_pr,
                _ssh_reviewer(),
                repo_path=None,
                clone_url="https://example.com/a/b.git",
                project_config=ProjectConfig(owner="apache", repo="spark"),
            )

        assert "produced 0 finding(s)" in caplog.text


@pytest.mark.django_db
class TestSecurityFocusWiring:
    """A ``review_focus="security"`` reviewer gets the project's security model
    bound into its review call; a general reviewer is left alone."""

    @staticmethod
    def _security_reviewer() -> AgentCLIReviewerConfig:
        return _ssh_reviewer(
            name="cursor-agent-security",
            cli_path="cursor-agent",
            review_focus="security",
        )

    def _run(
        self, db_pr: PullRequest, reviewer: AgentCLIReviewerConfig, pc: ProjectConfig
    ) -> MagicMock:
        db_pr.head_sha = "a" * 40
        db_pr.save()
        run_review = MagicMock(return_value=[])
        with (
            patch.object(RemoteSSHExecutor, "prepare_repo", return_value="/remote/spark"),
            patch(
                "franktheunicorn.worker.runner._resolve_remote_base_ref",
                return_value="origin/master",
            ),
            patch.object(
                RemoteSSHExecutor,
                "run",
                return_value=ExecResult(returncode=0, stdout="b" * 40, stderr=""),
            ),
            # Imported lazily inside _run_agent_cli_for_pr, so patching the
            # module attribute intercepts it.
            patch("franktheunicorn.review.agent_cli.run_agent_cli_review", run_review),
        ):
            _run_agent_cli_for_pr(
                db_pr,
                reviewer,
                repo_path=None,
                clone_url="https://example.com/a/b.git",
                project_config=pc,
            )
        return run_review

    def test_the_project_security_model_reaches_the_review(self, db_pr: PullRequest) -> None:
        run_review = self._run(
            db_pr,
            self._security_reviewer(),
            ProjectConfig(
                owner="apache",
                repo="spark",
                security_model="Submitted code is trusted.",
            ),
        )

        assert run_review.call_args.kwargs["security_model"] == "Submitted code is trusted."

    def test_a_general_reviewer_gets_no_security_model(self, db_pr: PullRequest) -> None:
        run_review = self._run(
            db_pr,
            _ssh_reviewer(),
            ProjectConfig(owner="apache", repo="spark", security_model="KEEP ME OUT"),
        )

        assert "security_model" not in run_review.call_args.kwargs

    def test_a_project_without_a_model_still_gets_reviewed(self, db_pr: PullRequest) -> None:
        """An unresolvable model is an empty prompt section, not a skip — the
        prompt itself says "not documented" and the review runs anyway."""
        run_review = self._run(
            db_pr,
            self._security_reviewer(),
            ProjectConfig(owner="no-such-owner", repo="no-such-repo"),
        )

        assert run_review.call_args.kwargs["security_model"] == ""


@pytest.mark.django_db
class TestMagpieSkillsWiring:
    """The runner resolves the Magpie skill block from the project's
    ``magpie_skills_enabled`` flag and the reviewer's focus, and passes it as
    ``magpie_skills`` — the one kwarg ``run_agent_cli_review`` threads into the
    prompt. A project that disables it passes an empty block."""

    @staticmethod
    def _security_reviewer() -> AgentCLIReviewerConfig:
        return _ssh_reviewer(
            name="cursor-agent-security", cli_path="cursor-agent", review_focus="security"
        )

    def _run(
        self,
        db_pr: PullRequest,
        reviewer: AgentCLIReviewerConfig,
        project_config: ProjectConfig | None,
    ) -> MagicMock:
        db_pr.head_sha = "a" * 40
        db_pr.save()
        run_review = MagicMock(return_value=[])
        with (
            patch.object(RemoteSSHExecutor, "prepare_repo", return_value="/remote/spark"),
            patch(
                "franktheunicorn.worker.runner._resolve_remote_base_ref",
                return_value="origin/master",
            ),
            patch.object(
                RemoteSSHExecutor,
                "run",
                return_value=ExecResult(returncode=0, stdout="b" * 40, stderr=""),
            ),
            patch("franktheunicorn.review.agent_cli.run_agent_cli_review", run_review),
        ):
            _run_agent_cli_for_pr(
                db_pr,
                reviewer,
                repo_path=None,
                clone_url="https://example.com/a/b.git",
                project_config=project_config,
            )
        return run_review

    def test_a_general_reviewer_gets_the_review_block(self, db_pr: PullRequest) -> None:
        run_review = self._run(db_pr, _ssh_reviewer(), ProjectConfig(owner="apache", repo="spark"))
        # The shipped lock vendors a file injected into "review", so the block
        # is non-empty when the project has not disabled it.
        assert run_review.call_args.kwargs["magpie_skills"].strip()

    def test_a_security_reviewer_gets_the_security_block(self, db_pr: PullRequest) -> None:
        run_review = self._run(
            db_pr, self._security_reviewer(), ProjectConfig(owner="apache", repo="spark")
        )
        block = run_review.call_args.kwargs["magpie_skills"]
        assert block.strip()
        # The security-triage classification rubric rides the security path.
        assert "VALID" in block

    def test_a_project_that_disables_it_gets_an_empty_block(self, db_pr: PullRequest) -> None:
        run_review = self._run(
            db_pr,
            _ssh_reviewer(),
            ProjectConfig(owner="apache", repo="spark", magpie_skills_enabled=False),
        )
        assert run_review.call_args.kwargs["magpie_skills"] == ""

    def test_a_configured_project_gets_the_block(self, db_pr: PullRequest) -> None:
        run_review = self._run(
            db_pr,
            _ssh_reviewer(),
            ProjectConfig(owner="apache", repo="spark"),
        )
        assert run_review.call_args.kwargs["magpie_skills"].strip()

    def test_a_project_with_no_config_file_still_gets_the_block(self, db_pr: PullRequest) -> None:
        """The runner's ``project_config=None`` branch (a PR whose project has no
        config file) defaults to enabled, so the block still rides the prompt."""
        run_review = self._run(db_pr, _ssh_reviewer(), project_config=None)
        assert run_review.call_args.kwargs["magpie_skills"].strip()


class TestStartupProbe:
    """An ssh reviewer is enabled optimistically, so startup is the only place
    the remote binary gets checked at all."""

    def test_a_wrapper_that_ignores_the_command_is_caught(self, caplog: Any) -> None:
        """The failure nothing else can see: exit 0, empty stdout, command never
        run. Downstream that is indistinguishable from a repo with no diff, so
        the review comes back clean and silent."""
        oc = OperatorConfig(agent_cli_reviewers=[_ssh_reviewer()])

        with (
            patch.object(
                RemoteSSHExecutor,
                "run",
                return_value=ExecResult(returncode=0, stdout="b" * 40, stderr=""),
            ),
            caplog.at_level(logging.INFO),
        ):
            _check_agent_cli_reviewers(oc)

        assert "did not run our command" in caplog.text
        assert any(r.levelno >= logging.WARNING for r in caplog.records)

    def test_a_missing_remote_binary_warns_at_startup(self, caplog: Any) -> None:
        oc = OperatorConfig(agent_cli_reviewers=[_ssh_reviewer()])

        with (
            patch.object(
                RemoteSSHExecutor,
                "run",
                side_effect=[
                    # The sentinel round-trips, so the command path is fine...
                    ExecResult(returncode=0, stdout="frank-remote-ok\n", stderr=""),
                    # ...the workspace is there...
                    ExecResult(returncode=0, stdout="/home/u/.frank-remote\n", stderr=""),
                    # ...but the binary is not.
                    ExecResult(returncode=1, stdout="", stderr="not found"),
                ],
            ),
            caplog.at_level(logging.INFO),
        ):
            _check_agent_cli_reviewers(oc)

        assert "not on the remote PATH" in caplog.text
        assert any(r.levelno >= logging.WARNING for r in caplog.records)

    def test_an_unreachable_remote_warns_at_startup(self, caplog: Any) -> None:
        oc = OperatorConfig(agent_cli_reviewers=[_ssh_reviewer()])

        with (
            patch.object(RemoteSSHExecutor, "run", return_value=None),
            caplog.at_level(logging.INFO),
        ):
            _check_agent_cli_reviewers(oc)

        assert "sf workspace ssh" in caplog.text
        assert any(r.levelno >= logging.WARNING for r in caplog.records)

    def test_a_present_remote_binary_is_reported_ok(self, caplog: Any) -> None:
        oc = OperatorConfig(agent_cli_reviewers=[_ssh_reviewer()])

        with (
            patch.object(
                RemoteSSHExecutor,
                "run",
                side_effect=[
                    ExecResult(returncode=0, stdout="frank-remote-ok\n", stderr=""),
                    ExecResult(returncode=0, stdout="/home/u/.frank-remote\n", stderr=""),
                    ExecResult(returncode=0, stdout="/usr/local/bin/claude\n", stderr=""),
                ],
            ),
            caplog.at_level(logging.INFO),
        ):
            _check_agent_cli_reviewers(oc)

        assert "/usr/local/bin/claude" in caplog.text
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    def test_every_configured_reviewer_gets_a_verdict(self, caplog: Any) -> None:
        """Silence about a reviewer is the thing being fixed, so no configured
        entry may go unmentioned."""
        oc = OperatorConfig(
            agent_cli_reviewers=[
                _ssh_reviewer(),
                AgentCLIReviewerConfig(name="codex", enabled=False),
                AgentCLIReviewerConfig(name="pi", enabled="auto", cli_path="pi-not-installed"),
            ]
        )

        with (
            patch.object(
                RemoteSSHExecutor,
                "run",
                side_effect=[
                    ExecResult(returncode=0, stdout="frank-remote-ok\n", stderr=""),
                    ExecResult(returncode=0, stdout="/home/u/.frank-remote\n", stderr=""),
                    ExecResult(returncode=0, stdout="/bin/claude\n", stderr=""),
                ],
            ),
            caplog.at_level(logging.INFO),
        ):
            _check_agent_cli_reviewers(oc)

        for name in ("claude", "codex", "pi"):
            assert f"'{name}'" in caplog.text, f"{name} got no verdict line"

    def test_a_missing_remote_workspace_is_named_at_startup(self, caplog: Any) -> None:
        """The review's failure message used to tell the operator to check this by
        hand; it is one round trip, so it is checked once here instead."""
        oc = OperatorConfig(agent_cli_reviewers=[_ssh_reviewer()])

        with (
            patch.object(
                RemoteSSHExecutor,
                "run",
                side_effect=[
                    ExecResult(returncode=0, stdout="frank-remote-ok\n", stderr=""),
                    ExecResult(returncode=1, stdout="", stderr="No such file or directory"),
                    ExecResult(returncode=0, stdout="/bin/claude\n", stderr=""),
                ],
            ),
            caplog.at_level(logging.INFO),
        ):
            _check_agent_cli_reviewers(oc)

        assert "does not exist on the remote" in caplog.text
        assert any(r.levelno >= logging.WARNING for r in caplog.records)

    def test_the_probe_never_disables_a_reviewer(self, caplog: Any) -> None:
        """A probe that fails for its own reasons — a slow bastion, a wrapper
        wanting a TTY — must not switch off a working reviewer."""
        oc = OperatorConfig(agent_cli_reviewers=[_ssh_reviewer()])

        with (
            patch.object(RemoteSSHExecutor, "run", side_effect=RuntimeError("boom")),
            caplog.at_level(logging.INFO),
        ):
            _check_agent_cli_reviewers(oc)

        assert "claude" in [rc.name for rc in resolve_agent_cli_reviewers(oc)]
        assert "leaving it enabled" in caplog.text


class TestCursorReviewer:
    """``cursor-agent``, seeded read-only.

    Its interface differs from claude's in a way that happens to converge:
    ``-p``/``--print`` is a boolean and the prompt is positional, where claude's
    ``-p`` carries the prompt. Both produce ``[-p, <prompt>]``.
    """

    @staticmethod
    def _cursor() -> AgentCLIReviewerConfig:
        return next(rc for rc in OperatorConfig().agent_cli_reviewers if rc.name == "cursor-agent")

    def test_the_binary_is_cursor_agent_not_cursor(self) -> None:
        """``cursor`` is the editor; ``cursor-agent`` is the headless CLI. The seed
        is named after the binary because cli_path defaults to name, so a friendlier
        name would have sent it looking for the wrong executable."""
        assert self._cursor().cli_argv == ["cursor-agent"]
        assert self._cursor().name == "cursor-agent"

    def test_it_runs_read_only(self) -> None:
        """``-p`` alone is documented as having "access to all tools, including
        write and shell", and this is a reviewer pointed at someone else's PR."""
        argv = list(self._cursor().cli_argv) + self._cursor().build_invocation("REVIEW")

        assert "--mode" in argv
        assert argv[argv.index("--mode") + 1] == "ask"

    def test_the_prompt_is_the_trailing_argument(self) -> None:
        argv = list(self._cursor().cli_argv) + self._cursor().build_invocation("REVIEW")

        assert argv == [
            "cursor-agent",
            "--trust",
            "--mode",
            "ask",
            "--output-format",
            "stream-json",
            "-p",
            "REVIEW",
        ]

    def test_it_passes_trust_because_otherwise_it_refuses_to_run(self) -> None:
        """Not a nicety. Every checkout frank drives an agent in is one frank
        created, so the first run in each is in a workspace cursor-agent has never
        been told to trust — and it exits 1 with empty stdout and "⚠ Workspace Trust
        Required", advising you to run it interactively, which a worker cannot.
        Verified against the real binary, along with ``--trust`` fixing it.

        ``--trust`` specifically, and not ``--yolo``: its own --help gives ``--yolo``
        as an alias for ``--force`` ("Force allow commands unless explicitly
        denied"), which is a far larger grant than "this is the directory I meant"
        and would undo the point of ``--mode ask``.
        """
        cursor = self._cursor()

        assert cursor.trust_args == ["--trust"]
        assert "--yolo" not in cursor.trust_args
        assert "--force" not in cursor.trust_args

    def test_claude_needs_no_trust_flag(self) -> None:
        """``claude --help``: "the workspace trust dialog is skipped when Claude is
        run in non-interactive mode (via -p, or when stdout is not a TTY)".
        Confirmed by running it in a directory absent from ~/.claude.json's project
        map — exit 0, and no entry added. So an empty list here is the correct
        answer, not an oversight."""
        claude = next(rc for rc in OperatorConfig().agent_cli_reviewers if rc.name == "claude")

        assert claude.trust_args == []

    def test_trust_survives_an_operator_overriding_the_mode(self) -> None:
        """The reason trust lives in its own field. Entries merge by *name*, not by
        field, so an operator setting ``extra_args`` replaces the seed's outright —
        which is exactly what someone changing ``--mode`` does, and folding trust in
        there would have silently broken their reviewer."""
        rc = AgentCLIReviewerConfig(
            name="cursor-agent", trust_args=["--trust"], extra_args=["--mode", "agent"]
        )

        argv = list(rc.cli_argv) + rc.build_invocation("REVIEW")

        assert argv == ["cursor-agent", "--trust", "--mode", "agent", "-p", "REVIEW"]

    def test_trust_args_land_after_the_subcommand_in_subcommand_mode(self) -> None:
        """A flag ahead of ``exec`` is a flag to the wrong parser."""
        rc = AgentCLIReviewerConfig(
            name="codex-ish",
            cli_path="codex",
            prompt_mode="subcommand",
            prompt_arg="exec",
            trust_args=["--trust-me"],
        )

        assert rc.build_invocation("REVIEW") == ["exec", "--trust-me", "REVIEW"]

    def test_it_is_auto_detected_not_forced_on(self) -> None:
        """Same contract as the other seeds: runs only if the binary is present."""
        assert self._cursor().enabled == "auto"

    def test_a_model_override_uses_cursors_own_flag(self) -> None:
        """``cursor-agent --model <m>`` matches the default model_flag."""
        rc = AgentCLIReviewerConfig(
            name="cursor-agent", model="gpt-5", extra_args=["--mode", "ask"]
        )

        argv = list(rc.cli_argv) + rc.build_invocation("REVIEW")

        assert argv == ["cursor-agent", "--model", "gpt-5", "--mode", "ask", "-p", "REVIEW"]

    def test_an_operator_can_still_override_the_mode(self) -> None:
        """Seeds merge field-by-field, so overriding extra_args replaces only that."""
        import tempfile

        from franktheunicorn.config.loader import load_operator_config

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "operator.yaml"
            path.write_text(
                "github_token: x\n"
                "agent_cli_reviewers:\n"
                '  - name: "cursor-agent"\n'
                "    extra_args: []\n"
            )
            oc = load_operator_config(path)

        cursor = next(rc for rc in oc.agent_cli_reviewers if rc.name == "cursor-agent")
        assert cursor.extra_args == []
        assert cursor.cli_argv == ["cursor-agent"], "the seeded cli_path survives"


@pytest.mark.django_db
class TestReviewerOutcomeLines:
    """The one-line outcome ``_run_review_tool_for_pr`` returns is what
    ``process_pr`` puts into the force-run WorkerCommand's log. Without it the
    per-reviewer result lived only in the worker log, and there a reviewer
    skipped on an ssh failure read exactly like one that found nothing."""

    def test_no_checkout_returns_the_reason(self, db_pr: PullRequest) -> None:
        with patch.object(RemoteSSHExecutor, "prepare_repo", return_value=None):
            outcome = _run_agent_cli_for_pr(
                db_pr,
                _ssh_reviewer(),
                repo_path=None,
                clone_url="https://example.com/a/b.git",
                project_config=ProjectConfig(owner="apache", repo="spark"),
            )

        assert outcome == "did not run: no usable checkout (remote.mode=ssh)"
        db_pr.refresh_from_db()
        assert db_pr.agent_runs["claude"]["status"] == "no-checkout"

    def test_a_clean_run_reports_zero_findings(self, db_pr: PullRequest) -> None:
        from franktheunicorn.worker.runner import _REMOTE

        with (
            patch(
                "franktheunicorn.worker.runner._resolve_cwd_for_tool",
                return_value=("/remote/spark", "origin/master", _REMOTE),
            ),
            patch(
                "franktheunicorn.review.agent_cli.run_agent_cli_review",
                return_value=[],
            ),
        ):
            outcome = _run_agent_cli_for_pr(
                db_pr,
                _ssh_reviewer(),
                repo_path=None,
                clone_url="https://example.com/a/b.git",
                project_config=ProjectConfig(owner="apache", repo="spark"),
            )

        assert outcome == "0 finding(s) → 0 draft(s)"
        db_pr.refresh_from_db()
        assert db_pr.agent_runs["claude"]["status"] == "ok"

    def test_a_raising_review_returns_failed(self, db_pr: PullRequest) -> None:
        from franktheunicorn.worker.runner import _REMOTE

        with (
            patch(
                "franktheunicorn.worker.runner._resolve_cwd_for_tool",
                return_value=("/remote/spark", "origin/master", _REMOTE),
            ),
            patch(
                "franktheunicorn.review.agent_cli.run_agent_cli_review",
                side_effect=RuntimeError("boom"),
            ),
        ):
            outcome = _run_agent_cli_for_pr(
                db_pr,
                _ssh_reviewer(),
                repo_path=None,
                clone_url="https://example.com/a/b.git",
                project_config=ProjectConfig(owner="apache", repo="spark"),
            )

        assert outcome.startswith("failed")
        db_pr.refresh_from_db()
        assert db_pr.agent_runs["claude"]["status"] == "failed"

    def test_a_merge_conflict_is_recorded(self, db_pr: PullRequest) -> None:
        """The template has rendered a "merge conflict" chip since agent_runs
        existed; until now no path ever wrote the status it keys on."""
        with (
            patch(
                "franktheunicorn.worker.runner._resolve_cwd_for_tool",
                return_value=("/checkout", "origin/master", None),
            ),
            patch("franktheunicorn.worker.runner._handle_merge_conflict") as mock_conflict,
        ):
            outcome = _run_agent_cli_for_pr(
                db_pr,
                _ssh_reviewer(),
                repo_path=None,
                clone_url="https://example.com/a/b.git",
                project_config=ProjectConfig(owner="apache", repo="spark"),
            )

        assert outcome == "skipped: does not merge cleanly onto origin/master"
        assert mock_conflict.called
        db_pr.refresh_from_db()
        assert db_pr.agent_runs["claude"]["status"] == "merge-conflict"

    def test_out_of_usage_is_not_recorded_as_a_turn(self, db_pr: PullRequest) -> None:
        """A recorded failure is never retried; this one should be once usage is back."""
        from franktheunicorn.worker.runner import _REMOTE

        with (
            patch(
                "franktheunicorn.worker.runner._resolve_cwd_for_tool",
                return_value=("/remote/spark", "origin/master", _REMOTE),
            ),
            patch(
                "franktheunicorn.review.agent_cli.run_agent_cli_review",
                side_effect=AgentCLIUsageLimitError("claude is out of usage"),
            ),
        ):
            outcome = _run_agent_cli_for_pr(
                db_pr,
                _ssh_reviewer(),
                repo_path=None,
                clone_url="https://example.com/a/b.git",
                project_config=ProjectConfig(owner="apache", repo="spark"),
            )

        assert outcome.startswith("paused")
        db_pr.refresh_from_db()
        assert "claude" not in (db_pr.agent_runs or {})

    def test_rate_limited_is_not_recorded_as_a_turn(self, db_pr: PullRequest) -> None:
        """A gateway 429 is "not now": the PR stays owed for a later pass."""
        from franktheunicorn.review.agent_cli import AgentCLIRateLimitError
        from franktheunicorn.worker.runner import _REMOTE

        with (
            patch(
                "franktheunicorn.worker.runner._resolve_cwd_for_tool",
                return_value=("/remote/spark", "origin/master", _REMOTE),
            ),
            patch(
                "franktheunicorn.review.agent_cli.run_agent_cli_review",
                side_effect=AgentCLIRateLimitError("pi was rate-limited"),
            ),
        ):
            outcome = _run_agent_cli_for_pr(
                db_pr,
                _ssh_reviewer(),
                repo_path=None,
                clone_url="https://example.com/a/b.git",
                project_config=ProjectConfig(owner="apache", repo="spark"),
            )

        assert outcome.startswith("rate-limited")
        db_pr.refresh_from_db()
        assert "claude" not in (db_pr.agent_runs or {})

    def test_no_llm_backends_owes_no_llm_review(self) -> None:
        """Owing it meant StubBackend's canned comments on real lines."""
        oc = OperatorConfig(agent_cli_reviewers=[_ssh_reviewer()])
        assert "llm" not in expected_review_sources(oc)
        assert "llm" in expected_review_sources(oc.model_copy(update={"mock_mode": True}))

    def test_a_paused_reviewer_is_not_owed(self) -> None:
        oc = OperatorConfig(agent_cli_reviewers=[_ssh_reviewer()])
        assert "claude" in expected_review_sources(oc)
        with patch("franktheunicorn.review.agent_cli.usage_paused", return_value=True):
            assert "claude" not in expected_review_sources(oc)

    def test_a_general_reviewer_gets_project_guidance(self, db_pr: PullRequest) -> None:
        """The security branch used to be the only one that saw review_guidance."""
        from franktheunicorn.worker.runner import _REMOTE

        seen: dict[str, Any] = {}

        def _capture(*_args: Any, **kwargs: Any) -> list[Any]:
            seen.update(kwargs)
            return []

        guidance = "Let's target 4.4, the 4.3 RC is about to cut."
        with (
            patch(
                "franktheunicorn.worker.runner._resolve_cwd_for_tool",
                return_value=("/remote/spark", "origin/master", _REMOTE),
            ),
            patch("franktheunicorn.review.agent_cli.run_agent_cli_review", side_effect=_capture),
        ):
            _run_agent_cli_for_pr(
                db_pr,
                _ssh_reviewer(),
                repo_path=None,
                clone_url="https://example.com/a/b.git",
                project_config=ProjectConfig(
                    owner="apache",
                    repo="spark",
                    review_guidance=guidance,
                    review_areas_of_interest=["vector type — flag"],
                ),
            )

        assert seen["review_guidance"] == guidance
        assert seen["review_areas_of_interest"] == ["vector type — flag"]
        # A plain descriptor is never matched, so nothing is pointed out.
        assert seen["matched_areas"] == []
        assert "security_model" not in seen

    def test_the_areas_a_pr_matched_are_pointed_out_to_the_agent(self, db_pr: PullRequest) -> None:
        from franktheunicorn.worker.runner import _REMOTE

        seen: dict[str, Any] = {}

        def _capture(*_args: Any, **kwargs: Any) -> list[Any]:
            seen.update(kwargs)
            return []

        with (
            patch(
                "franktheunicorn.worker.runner._resolve_cwd_for_tool",
                return_value=("/remote/spark", "origin/master", _REMOTE),
            ),
            patch("franktheunicorn.review.agent_cli.run_agent_cli_review", side_effect=_capture),
        ):
            _run_agent_cli_for_pr(
                db_pr,  # changes sql/catalyst/rules/Optimizer.scala
                _ssh_reviewer(),
                repo_path=None,
                clone_url="https://example.com/a/b.git",
                project_config=ProjectConfig(
                    owner="apache",
                    repo="spark",
                    review_areas_of_interest=[
                        {
                            "name": "Optimizer",
                            "description": "Ask about rule order.",
                            "paths": ["sql/catalyst/"],
                        },
                        {"name": "Kubernetes", "paths": ["resource-managers/"]},
                    ],
                ),
            )

        assert seen["review_areas_of_interest"] == [
            "Optimizer — Ask about rule order.",
            "Kubernetes",
        ]
        assert seen["matched_areas"] == [
            "Optimizer: Ask about rule order. (matched: changed files match `sql/catalyst/`)"
        ]


TWO_MODELS_YAML = """\
github_username: holdenk
github_token: "x"
agent_cli_reviewers:
  - name: "cursor-agent"
    command: "cursor"
    enabled: true
    model: "glm-5.2"
    model_flag: "--model"
    prompt_mode: "flag"
    prompt_arg: "-p"
    extra_args: ["--mode", "ask"]
    remote:
      mode: ssh
      ssh_command: ["sf", "workspace", "ssh", "--no-et"]
      remote_workspace_dir: ~/.frank-remote
  - name: "cursor-agent-k3-max"
    command: "cursor-agent"
    enabled: true
    model: "kimi-k3-max"
    model_flag: "--model"
    prompt_mode: "flag"
    prompt_arg: "-p"
    extra_args: ["--mode", "ask"]
    remote:
      mode: ssh
      ssh_command: ["sf", "workspace", "ssh", "--no-et"]
      remote_workspace_dir: ~/.frank-remote
"""


class TestTwoModelsOnOneCommand:
    def test_the_yaml_shape_keeps_both_models(self, tmp_path: Path) -> None:
        oc = _load(tmp_path, TWO_MODELS_YAML)
        by_name = {rc.name: rc for rc in oc.agent_cli_reviewers}

        glm = by_name["cursor-agent"]
        k3 = by_name["cursor-agent-k3-max"]
        assert glm.cli_argv == ["cursor"]
        assert glm.model == "glm-5.2"
        assert glm.trust_args == ["--trust"]
        assert glm.remote.ssh_command == ["sf", "workspace", "ssh", "--no-et"]
        assert k3.cli_argv == ["cursor-agent"]
        assert k3.model == "kimi-k3-max"
        assert k3.trust_args == ["--trust"]
        assert [rc.name for rc in oc.agent_cli_reviewers].count("cursor-agent") == 1

        resolved = {rc.name: rc for rc in resolve_agent_cli_reviewers(oc)}
        assert resolved["cursor-agent"].model == "glm-5.2"
        assert resolved["cursor-agent-k3-max"].model == "kimi-k3-max"


class TestReadOnlyStartupLine:
    """The startup check names the read-only flags in use, and says so loudly
    when an override has taken them away from a binary that had them."""

    @staticmethod
    def _local(**fields: Any) -> AgentCLIReviewerConfig:
        return AgentCLIReviewerConfig(name="claude", enabled=True, cli_path="claude", **fields)

    def test_the_enabled_line_names_the_flags(self, caplog: Any) -> None:
        oc = OperatorConfig(agent_cli_reviewers=[self._local()])
        with caplog.at_level(logging.INFO):
            _check_agent_cli_reviewers(oc)
        assert (
            "read-only via --setting-sources user --strict-mcp-config --tools Read,Grep,Glob"
            in caplog.text
        )
        assert not any(r.levelno >= logging.WARNING for r in caplog.records)

    def test_an_override_to_nothing_on_a_launcher_warns(self, caplog: Any) -> None:
        oc = OperatorConfig(
            agent_cli_reviewers=[
                AgentCLIReviewerConfig(
                    name="claude-uv", enabled=True, cli_path="uv run claude", readonly_args=[]
                )
            ]
        )
        with caplog.at_level(logging.INFO):
            _check_agent_cli_reviewers(oc)
        warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("claude runs without read-only flags" in m for m in warnings)

    def test_an_agent_frank_has_no_flags_for_warns(self, caplog: Any) -> None:
        oc = OperatorConfig(
            agent_cli_reviewers=[
                AgentCLIReviewerConfig(name="gemini", enabled=True, cli_path="gemini")
            ]
        )
        with caplog.at_level(logging.INFO):
            _check_agent_cli_reviewers(oc)
        warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("frank has no read-only flags for gemini" in m for m in warnings)

    def test_an_override_to_nothing_warns(self, caplog: Any) -> None:
        oc = OperatorConfig(agent_cli_reviewers=[self._local(readonly_args=[])])
        with caplog.at_level(logging.INFO):
            _check_agent_cli_reviewers(oc)
        warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("without read-only flags" in r.getMessage() for r in warnings)


@pytest.mark.django_db
class TestUsageLimitFallback:
    """While cursor is out of usage its turn goes to a fallback, once per PR."""

    def _oc(self) -> OperatorConfig:
        oc = OperatorConfig(
            agent_cli_reviewers=[
                AgentCLIReviewerConfig(name="cursor-agent", fallback=["coco", "codex-lmao"]),
                AgentCLIReviewerConfig(
                    name="cursor-agent-grok", cli_path="cursor-agent", fallback=["coco"]
                ),
                AgentCLIReviewerConfig(name="coco", cli_path="cortex", enabled=False),
                AgentCLIReviewerConfig(name="codex-lmao", cli_path="codex", enabled=False),
            ]
        )
        return oc

    def _turns(
        self, db_pr: PullRequest, paused: set[str], status: str = "ok"
    ) -> tuple[list[str], list[str]]:
        from franktheunicorn.worker.runner import _take_agent_cli_turn, record_agent_run

        oc = self._oc()
        ran_names: list[str] = []
        ran: dict[str, str] = {}
        outcomes = []

        def _run(rc: AgentCLIReviewerConfig) -> str:
            ran_names.append(rc.name)
            record_agent_run(db_pr, rc.name, status=status)
            return status

        with patch(
            "franktheunicorn.review.agent_cli.usage_paused",
            side_effect=lambda rc: rc.cli_path in paused,
        ):
            for reviewer in oc.agent_cli_reviewers[:2]:
                outcomes.append(
                    _take_agent_cli_turn(
                        db_pr,
                        reviewer,
                        oc,
                        force=False,
                        run=_run,
                        ran=ran,
                        log=lambda _m: None,
                    )
                )
        return ran_names, outcomes

    def test_one_fallback_run_covers_every_paused_reviewer(self, db_pr: PullRequest) -> None:
        ran, outcomes = self._turns(db_pr, {"cursor-agent"})
        assert ran == ["coco"]
        assert all(o.startswith("paused; coco took its turn") for o in outcomes)
        db_pr.refresh_from_db()
        assert db_pr.agent_runs["cursor-agent"]["status"] == "fallback:coco"
        assert db_pr.agent_runs["cursor-agent-grok"]["status"] == "fallback:coco"

    def test_a_failed_fallback_does_not_cover(self, db_pr: PullRequest) -> None:
        ran, _ = self._turns(db_pr, {"cursor-agent"}, status="no-checkout")
        assert ran == ["coco", "codex-lmao"]
        db_pr.refresh_from_db()
        assert "cursor-agent" not in db_pr.agent_runs

    def test_a_fallback_that_reviewed_this_head_is_not_rerun(self, db_pr: PullRequest) -> None:
        from franktheunicorn.worker.runner import record_agent_run

        record_agent_run(db_pr, "coco", status="ok")
        ran, outcomes = self._turns(db_pr, {"cursor-agent"})
        assert ran == []
        assert outcomes[0].startswith("paused; coco took its turn")

    def test_the_next_fallback_when_the_first_is_paused_too(self, db_pr: PullRequest) -> None:
        ran, outcomes = self._turns(db_pr, {"cursor-agent", "cortex"})
        assert ran == ["codex-lmao"]
        assert outcomes[1].startswith("paused: its CLI hit a usage limit")

    def test_owed_while_a_fallback_is_free(self) -> None:
        oc = self._oc()
        oc._resolved_agent_cli_reviewers = oc.agent_cli_reviewers[:2]
        with patch(
            "franktheunicorn.review.agent_cli.usage_paused",
            side_effect=lambda rc: rc.cli_path in {"cursor-agent", "cortex"},
        ):
            sources = expected_review_sources(oc)
        assert "cursor-agent" in sources
        assert "cursor-agent-grok" not in sources

    def test_an_uninstalled_auto_fallback_is_not_a_fallback(self) -> None:
        from franktheunicorn.worker.runner import _fallbacks

        primary = AgentCLIReviewerConfig(name="cursor-agent", fallback=["ghost"])
        oc = OperatorConfig(agent_cli_reviewers=[primary, AgentCLIReviewerConfig(name="ghost")])
        assert _fallbacks(primary, oc) == []


@pytest.mark.django_db
class TestUnavailableFallback:
    @pytest.mark.parametrize("status", ["failed", "no-checkout"])
    def test_unavailable_primary_uses_fallback(self, db_pr: PullRequest, status: str) -> None:
        from franktheunicorn.worker.runner import _take_agent_cli_turn, record_agent_run

        primary = AgentCLIReviewerConfig(name="codex", enabled=True, fallback=["cursor-agent"])
        fallback = AgentCLIReviewerConfig(name="cursor-agent", enabled=False)
        oc = OperatorConfig(agent_cli_reviewers=[primary, fallback])
        names: list[str] = []

        def run(rc: AgentCLIReviewerConfig) -> str:
            names.append(rc.name)
            record_agent_run(db_pr, rc.name, status=status if rc is primary else "ok")
            return "outcome"

        with patch("franktheunicorn.review.agent_cli.usage_paused", return_value=False):
            outcome = _take_agent_cli_turn(
                db_pr, primary, oc, force=False, run=run, ran={}, log=lambda msg: None
            )
        assert names == ["codex", "cursor-agent"]
        assert outcome.startswith("unavailable; cursor-agent took its turn")
        db_pr.refresh_from_db()
        assert db_pr.agent_runs["codex"]["status"] == "fallback:cursor-agent"

    @pytest.mark.parametrize("status", ["ok", "merge-conflict"])
    def test_completed_or_conflicted_primary_does_not_fall_back(
        self, db_pr: PullRequest, status: str
    ) -> None:
        from franktheunicorn.worker.runner import _take_agent_cli_turn, record_agent_run

        primary = AgentCLIReviewerConfig(name="codex", fallback=["cursor-agent"])
        oc = OperatorConfig(
            agent_cli_reviewers=[
                primary,
                AgentCLIReviewerConfig(name="cursor-agent", enabled=False),
            ]
        )
        names: list[str] = []

        def run(rc: AgentCLIReviewerConfig) -> str:
            names.append(rc.name)
            record_agent_run(db_pr, rc.name, status=status, findings=0)
            return status

        with patch("franktheunicorn.review.agent_cli.usage_paused", return_value=False):
            outcome = _take_agent_cli_turn(
                db_pr, primary, oc, force=True, run=run, ran={}, log=lambda msg: None
            )
        assert outcome == status
        assert names == ["codex"]

    def test_missing_auto_primary_is_scheduled_when_fallback_is_installed(self) -> None:
        primary = AgentCLIReviewerConfig(name="codex", fallback=["cursor-agent"])
        oc = OperatorConfig(
            agent_cli_reviewers=[
                primary,
                AgentCLIReviewerConfig(name="cursor-agent", enabled=False),
            ]
        )
        with patch(
            "shutil.which", side_effect=lambda cmd: "/bin/cursor" if cmd == "cursor-agent" else None
        ):
            assert resolve_agent_cli_reviewers(oc) == [primary]

    def test_state_gate_after_checkout_cleans_branch_without_calling_model(
        self, db_pr: PullRequest
    ) -> None:
        with (
            patch(
                "franktheunicorn.worker.runner._resolve_cwd_for_tool",
                return_value=("/checkout", "origin/main", "temp"),
            ),
            patch("franktheunicorn.worker.runner._cleanup_review_branch") as cleanup,
            patch("franktheunicorn.review.agent_cli.run_agent_cli_review") as review,
        ):
            outcome = _run_agent_cli_for_pr(
                db_pr,
                AgentCLIReviewerConfig(name="codex"),
                repo_path=None,
                can_review=lambda: False,
            )
        review.assert_not_called()
        cleanup.assert_called_once()
        assert outcome.startswith("skipped: upstream PR state")
        assert not db_pr.agent_runs
