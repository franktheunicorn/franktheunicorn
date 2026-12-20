"""The suite-wide guards in the root ``conftest.py``.

They exist because one test reached the worker's clone step unstubbed: it
cloned apache/spark over the network on every run, and beside a live install
it fetched and hard-reset the clone the worker was using.
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

import pytest
from django.conf import settings

from franktheunicorn.worker.commands import _ensure_fresh_repo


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
