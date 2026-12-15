"""Tests for scripts/setup_env.sh, the .env walkthrough behind ``make setup``."""

from __future__ import annotations

import os
import pty
import re
import select
import shutil
import subprocess
import termios
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "setup_env.sh"
SECRET_VARS = ("GITHUB_TOKEN", "GH_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GOOGLE_API_KEY")

# GET /user as GitHub answers it for a classic PAT; keeps the tests off the network.
FAKE_CURL = """#!/bin/sh
case "$*" in
  *-sI*) printf 'HTTP/2 200\\r\\nX-OAuth-Scopes: repo, read:org\\r\\n' ;;
  *) printf '{"login":"octocat"}' ;;
esac
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "scripts").mkdir()
    shutil.copy(SCRIPT, tmp_path / "scripts" / "setup_env.sh")
    (tmp_path / ".env.example").write_text("FRANK_GITHUB_TOKEN=\nANTHROPIC_API_KEY=\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("curl", FAKE_CURL), ("gh", "#!/bin/sh\nexit 1\n")):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    return tmp_path


def _env(repo: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in SECRET_VARS}
    env["PATH"] = f"{repo / 'bin'}:/usr/bin:/bin"
    env.update(extra)
    return env


def _run(repo: Path, **extra: str) -> subprocess.CompletedProcess[str]:
    # A new session has no controlling terminal, so /dev/tty can't open: CI, a pipe.
    return subprocess.run(
        [str(repo / "scripts" / "setup_env.sh")],
        env=_env(repo, **extra),
        capture_output=True,
        text=True,
        start_new_session=True,
        check=True,
    )


def _dotenv(repo: Path) -> dict[str, str]:
    lines = (repo / ".env").read_text().splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line)


def test_no_tty_copies_example_and_says_where_keys_come_from(repo: Path) -> None:
    result = _run(repo)
    assert _dotenv(repo) == {"FRANK_GITHUB_TOKEN": "", "ANTHROPIC_API_KEY": ""}
    assert "github.com/settings/tokens/new" in result.stdout
    assert "console.anthropic.com/settings/keys" in result.stdout


def test_no_tty_saves_shell_llm_key_but_not_a_ci_github_token(repo: Path) -> None:
    _run(repo, GITHUB_TOKEN="ghp_ci_job", OPENAI_API_KEY="sk-shell")
    env = _dotenv(repo)
    assert env["FRANK_GITHUB_TOKEN"] == ""
    assert env["OPENAI_API_KEY"] == "sk-shell"


def test_rerun_keeps_existing_values(repo: Path) -> None:
    (repo / ".env").write_text("FRANK_GITHUB_TOKEN=ghp_mine\nANTHROPIC_API_KEY=sk-mine\n")
    _run(repo, GITHUB_TOKEN="ghp_other", ANTHROPIC_API_KEY="sk-other")
    assert _dotenv(repo) == {"FRANK_GITHUB_TOKEN": "ghp_mine", "ANTHROPIC_API_KEY": "sk-mine"}


def _run_interactive(repo: Path, answers: list[str], **extra: str) -> str:
    """Run under a pty, answering each prompt in turn; returns everything shown."""
    pid, fd = pty.fork()
    if pid == 0:  # child: the pty is now the controlling terminal
        os.chdir(repo)
        os.execve(str(repo / "scripts" / "setup_env.sh"), ["setup_env.sh"], _env(repo, **extra))
    shown = b""
    pending = list(answers)
    # Where the last answer went in. A prompt is new output ending in ":" since
    # then: the newline the pty echoes after an answer (ECHONL) and the one the
    # script prints leave the *whole* transcript still ending in "...:", and
    # answering that again typed the next answer while the previous `read -s`
    # was restoring echo — so it was echoed, about half the time.
    answered_at = 0
    while True:
        ready, _, _ = select.select([fd], [], [], 10)
        if not ready:
            os.kill(pid, 9)
            raise AssertionError(f"setup_env.sh hung; output so far:\n{shown.decode()}")
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        shown += chunk
        since = re.sub(rb"\x1b\[[0-9;]*m", b"", shown[answered_at:]).rstrip()
        if pending and since.endswith(b":"):
            # Answer once `read -s` has turned echo off, or the pty echoes the secret.
            deadline = time.monotonic() + 5
            while termios.tcgetattr(fd)[3] & termios.ECHO:
                if time.monotonic() > deadline:
                    os.kill(pid, 9)
                    raise AssertionError(f"prompt left echo on:\n{shown.decode()}")
                time.sleep(0.01)
            os.write(fd, pending.pop(0).encode() + b"\n")
            answered_at = len(shown)
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0, shown.decode()
    return shown.decode()


def test_prompts_hide_keys_and_stop_after_the_first_llm_key(repo: Path) -> None:
    # GitHub token, then skip Anthropic, then an OpenAI key; Gemini is never asked.
    shown = _run_interactive(repo, ["ghp_typed", "", "sk-typed"])
    env = _dotenv(repo)
    assert env["FRANK_GITHUB_TOKEN"] == "ghp_typed"
    assert env["OPENAI_API_KEY"] == "sk-typed"
    assert "GOOGLE_API_KEY" not in env
    assert "ghp_typed" not in shown and "sk-typed" not in shown
    assert "Hi, octocat" in shown


def test_interactive_borrows_shell_github_token_and_custom_llm_key_counts(repo: Path) -> None:
    (repo / ".env").write_text("FRANK_GITHUB_TOKEN=\nFRANK_LLM_API_KEY=from-setup-llm\n")
    shown = _run_interactive(repo, [], GITHUB_TOKEN="ghp_shell")
    assert _dotenv(repo)["FRANK_GITHUB_TOKEN"] == "ghp_shell"
    assert "ghp_shell" not in shown
    assert "Hi, octocat" in shown
    assert "input hidden" not in shown
