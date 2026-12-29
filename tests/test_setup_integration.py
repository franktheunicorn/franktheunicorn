"""
End-to-end integration tests for the setup wizard.

Validates the full chain: wizard → YAML file → load config → backends
initialise → draft_review produces drafts. This is the "new person"
experience — run the wizard, get a working system.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from franktheunicorn.config.loader import load_operator_config
from franktheunicorn.core.models import PullRequest
from franktheunicorn.review.backends import get_backend
from franktheunicorn.review.drafter import draft_review

# The wizard asks two services about the credentials it is handed: GitHub, whose
# token this is, and the provider, which models the key can use. The ones below
# are made up and both services answer 401 to them, so the wizard carries on
# with what was typed. These two patches stand in for those answers: no
# username to offer, and no models to choose from.
_GITHUB_DOES_NOT_KNOW_THE_TOKEN = patch(
    "franktheunicorn.backends.github.infer_github_username", return_value=""
)
_NO_DISCOVERY = patch(
    "franktheunicorn.core.management.commands.setup_llm.discover_models_verbose",
    return_value=([], ""),
)


@pytest.mark.django_db
@pytest.mark.integration
class TestWizardEndToEnd:
    """Test that the setup wizard produces config that actually works."""

    def test_stub_wizard_generates_working_config(
        self,
        tmp_path: Path,
        db_pr: PullRequest,
        spark_project_config: Any,
    ) -> None:
        """Wizard with stub/skip → load config → draft_review works."""
        from django.core.management import call_command

        output_path = tmp_path / "operator.yaml"
        inputs = [
            "holdenk",  # github_username
            "direct but kind",  # review_style
            "7",  # provider: skip/stub
            "skip",  # additional forges: skip
            "",  # projects: skip
            "n",  # coderabbit: no
            "n",  # claude_cli: no
            "n",  # snowflake_review: no
            "n",  # agent_feedback: no
        ]
        with (
            patch("builtins.input", side_effect=inputs),
            patch.dict("os.environ", {"FRANK_GITHUB_TOKEN": "ghp_test"}),
            _GITHUB_DOES_NOT_KNOW_THE_TOKEN,
        ):
            call_command("setup_llm", output=str(output_path))

        # Step 1: Wizard wrote valid YAML
        assert output_path.exists()
        raw = yaml.safe_load(output_path.read_text())
        assert isinstance(raw, dict)

        # Step 2: Config loader can parse it (FRANK_GITHUB_TOKEN must be set)
        with patch.dict("os.environ", {"FRANK_GITHUB_TOKEN": "ghp_test"}):
            config = load_operator_config(output_path)
        assert config.github_username == "holdenk"
        assert config.review_style == "direct but kind"
        assert config.llm_backends == []  # stub = no backends

        # Step 3: draft_review works with this config (falls back to stub)
        drafts = draft_review(db_pr, spark_project_config, config)
        assert len(drafts) > 0
        assert all(d.status == "pending" for d in drafts)
        assert all("agent" in d.sources for d in drafts)

    def test_single_backend_wizard_generates_working_config(
        self,
        tmp_path: Path,
        db_pr: PullRequest,
        spark_project_config: Any,
    ) -> None:
        """Wizard with claude → load config → backends init → drafts work."""
        from django.core.management import call_command

        output_path = tmp_path / "operator.yaml"
        inputs = [
            "holdenk",
            "direct but kind",
            "1",  # claude
            "claude-sonnet-4-20250514",  # model
            "0.3",  # temperature
            "skip",  # additional forges: skip
            "",  # projects: skip
            "n",  # coderabbit: no
            "n",  # claude_cli: no
            "n",  # snowflake_review: no
            "n",  # agent_feedback: no
        ]
        with (
            patch("builtins.input", side_effect=inputs),
            patch.dict(
                "os.environ", {"ANTHROPIC_API_KEY": "sk-test", "FRANK_GITHUB_TOKEN": "ghp_test"}
            ),
            _GITHUB_DOES_NOT_KNOW_THE_TOKEN,
            _NO_DISCOVERY,
        ):
            call_command("setup_llm", output=str(output_path))

        # Load and validate
        with patch.dict("os.environ", {"FRANK_GITHUB_TOKEN": "ghp_test"}):
            config = load_operator_config(output_path)
        assert len(config.llm_backends) == 1
        assert config.llm_backends[0].provider == "claude"
        assert config.llm_backends[0].model == "claude-sonnet-4-20250514"
        assert config.llm_backends[0].api_key_env == "ANTHROPIC_API_KEY"

        # Backend initialises without error
        backend = get_backend(config.llm_backends[0])
        assert type(backend).__name__ == "ClaudeBackend"

    def test_multi_backend_wizard_generates_working_config(
        self,
        tmp_path: Path,
        db_pr: PullRequest,
        spark_project_config: Any,
    ) -> None:
        """Wizard with claude+ollama → load config → both backends init."""
        from django.core.management import call_command

        output_path = tmp_path / "operator.yaml"
        inputs = [
            "holdenk",
            "direct but kind",
            "1,4",  # claude + ollama
            "claude-sonnet-4-20250514",  # claude model
            "0.3",  # claude temperature
            "http://localhost:11434",  # ollama base_url (asked first)
            "qwen2.5-coder:14b",  # ollama model (asked second, after discovery)
            "n",  # generate Docker Compose: no
            "skip",  # additional forges: skip
            "",  # projects: skip
            "n",  # coderabbit: no
            "n",  # claude_cli: no
            "n",  # snowflake_review: no
            "n",  # agent_feedback: no
        ]
        with (
            patch("builtins.input", side_effect=inputs),
            patch.dict(
                "os.environ", {"ANTHROPIC_API_KEY": "sk-test", "FRANK_GITHUB_TOKEN": "ghp_test"}
            ),
            patch("shutil.which", return_value="/usr/bin/ollama"),
            patch(
                "franktheunicorn.review.backends.ollama_backend.recommend_local_model",
                return_value=("qwen2.5-coder:14b", "12GB VRAM available"),
            ),
            _GITHUB_DOES_NOT_KNOW_THE_TOKEN,
            _NO_DISCOVERY,
        ):
            call_command("setup_llm", output=str(output_path))

        # Load and validate
        with patch.dict("os.environ", {"FRANK_GITHUB_TOKEN": "ghp_test"}):
            config = load_operator_config(output_path)
        assert len(config.llm_backends) == 2

        # Both backends initialise
        backends = [get_backend(bc) for bc in config.llm_backends]
        backend_names = [type(b).__name__ for b in backends]
        assert "ClaudeBackend" in backend_names
        assert "OllamaBackend" in backend_names

    def test_legacy_llm_field_yaml_loads_and_works(
        self,
        tmp_path: Path,
        db_pr: PullRequest,
        spark_project_config: Any,
    ) -> None:
        """Legacy ``llm:`` YAML (single backend) loads and produces drafts."""
        config_path = tmp_path / "operator.yaml"
        config_path.write_text(
            "github_username: holdenk\nreview_style: direct\nllm:\n  provider: stub\n"
        )

        config = load_operator_config(config_path)
        # Legacy field promoted to llm_backends
        assert len(config.llm_backends) == 1
        assert config.llm_backends[0].provider == "stub"

        drafts = draft_review(db_pr, spark_project_config, config)
        assert len(drafts) > 0

    def test_wizard_with_coderabbit_generates_valid_config(
        self,
        tmp_path: Path,
    ) -> None:
        """Wizard with CodeRabbit enabled → valid config with both sections."""
        from django.core.management import call_command

        output_path = tmp_path / "operator.yaml"
        inputs = [
            "holdenk",
            "direct but kind",
            "1",  # claude
            "claude-sonnet-4-20250514",
            "0.3",
            "skip",  # additional forges: skip
            "",  # projects: skip
            "y",  # coderabbit: yes
            "n",  # coderabbit remote: no (ssh detected via patched which)
            "n",  # claude_cli: no
            "n",  # snowflake_review: no
            "n",  # agent_feedback: no
        ]
        with (
            patch("builtins.input", side_effect=inputs),
            patch.dict(
                "os.environ", {"ANTHROPIC_API_KEY": "sk-test", "FRANK_GITHUB_TOKEN": "ghp_test"}
            ),
            patch("shutil.which", return_value="/usr/bin/coderabbit"),
            _GITHUB_DOES_NOT_KNOW_THE_TOKEN,
            _NO_DISCOVERY,
        ):
            call_command("setup_llm", output=str(output_path))

        with patch.dict("os.environ", {"FRANK_GITHUB_TOKEN": "ghp_test"}):
            config = load_operator_config(output_path)
        assert len(config.llm_backends) == 1
        assert config.coderabbit.enabled is True
        assert config.coderabbit.cli_path == "coderabbit"


@pytest.mark.django_db
class TestConfigRoundTrip:
    """Test that configs written and re-read produce the same model."""

    def test_multi_backend_yaml_roundtrip(self, tmp_path: Path) -> None:
        """Write multi-backend config → read back → same values."""
        config_path = tmp_path / "operator.yaml"
        original = {
            "github_username": "holdenk",
            "review_style": "thorough",
            "llm_backends": [
                {
                    "provider": "claude",
                    "model": "claude-sonnet-4-20250514",
                    "api_key_env": "ANTHROPIC_API_KEY",
                    "temperature": 0.2,
                    "max_tokens": 8192,
                },
                {
                    "provider": "ollama",
                    "model": "qwen2.5-coder:32b",
                    "base_url": "http://gpu-box:11434",
                },
            ],
            "coderabbit": {"enabled": True, "cli_path": "/usr/local/bin/coderabbit"},
        }
        with config_path.open("w") as f:
            yaml.dump(original, f)

        config = load_operator_config(config_path)
        assert config.github_username == "holdenk"
        assert len(config.llm_backends) == 2
        assert config.llm_backends[0].provider == "claude"
        assert config.llm_backends[0].temperature == 0.2
        assert config.llm_backends[0].max_tokens == 8192
        assert config.llm_backends[1].provider == "ollama"
        assert config.llm_backends[1].base_url == "http://gpu-box:11434"
        assert config.coderabbit.enabled is True

    def test_empty_config_uses_defaults(self, tmp_path: Path) -> None:
        """Empty YAML file → valid config with all defaults."""
        config_path = tmp_path / "operator.yaml"
        config_path.write_text("")

        config = load_operator_config(config_path)
        assert config.github_username == ""
        assert config.llm_backends == []
        assert config.coderabbit.enabled is False

    def test_partial_backend_config_uses_defaults(self, tmp_path: Path) -> None:
        """Backend with only provider → other fields use defaults."""
        config_path = tmp_path / "operator.yaml"
        config_path.write_text("llm_backends:\n  - provider: openai\n")

        config = load_operator_config(config_path)
        assert len(config.llm_backends) == 1
        assert config.llm_backends[0].provider == "openai"
        assert config.llm_backends[0].model == ""  # default
        assert config.llm_backends[0].temperature == 0.3  # default
        assert config.llm_backends[0].max_tokens == 4096  # default

    def test_invalid_backend_provider_still_loads(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Unknown provider → config loads with warning, backend falls back to stub."""
        import logging

        config_path = tmp_path / "operator.yaml"
        config_path.write_text("llm_backends:\n  - provider: deepseek\n")

        with caplog.at_level(logging.WARNING):
            config = load_operator_config(config_path)

        assert len(config.llm_backends) == 1
        assert config.llm_backends[0].provider == "deepseek"
        assert "Unknown LLM provider" in caplog.text

        # Falls back to stub
        backend = get_backend(config.llm_backends[0])
        assert type(backend).__name__ == "StubBackend"
