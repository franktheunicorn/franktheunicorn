"""``team:`` in operator.yaml — the logins behind the "My Team" tab."""

from __future__ import annotations

from franktheunicorn.config.models import OperatorConfig, TeamConfig


def test_empty_by_default() -> None:
    assert OperatorConfig().team.members == []


def test_members_are_trimmed_unprefixed_and_deduplicated() -> None:
    cfg = TeamConfig(members=[" @cloud-fan ", "", "Cloud-Fan", "dongjoon-hyun", "  "])

    assert cfg.members == ["cloud-fan", "dongjoon-hyun"]


def test_loaded_from_operator_yaml_shape() -> None:
    cfg = OperatorConfig.model_validate({"team": {"members": ["zhengruifeng"]}})

    assert cfg.team.members == ["zhengruifeng"]
