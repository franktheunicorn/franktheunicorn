"""The 0100 backfill: rows classified before ``lane`` existed land in the right tab."""

from __future__ import annotations

from importlib import import_module

import pytest
from django.apps import apps

from franktheunicorn.core.models import CIFailureAssessment
from tests.factories import CIFailureAssessmentFactory

_MIGRATION = import_module("franktheunicorn.core.migrations.0100_cifailureassessment_lane")


@pytest.mark.django_db
def test_backfill_reads_the_lane_off_the_stored_findings() -> None:
    def row(status: str, *causes: str) -> CIFailureAssessment:
        made: CIFailureAssessment = CIFailureAssessmentFactory(
            status=status, failures=[{"jobs": ["j"], "cause": c} for c in causes], lane=""
        )
        return made

    flake = row("classified", "flake", "pre-existing")
    real = row("classified", "flake", "pr")
    unclear = row("classified", "unknown")
    empty = row("classified")
    waiting = row("unclassified")

    _MIGRATION.backfill_lane(apps, None)

    lanes = {r.pk: r.lane for r in CIFailureAssessment.objects.all()}
    assert lanes == {
        flake.pk: "flake",
        real.pk: "real",
        unclear.pk: "real",
        empty.pk: "real",
        waiting.pk: "",
    }


@pytest.mark.django_db
def test_0101_moves_base_branch_breakages_out_of_the_flakes() -> None:
    split = import_module("franktheunicorn.core.migrations.0101_cifailureassessment_lane_base")

    def row(lane: str, *causes: str) -> CIFailureAssessment:
        made: CIFailureAssessment = CIFailureAssessmentFactory(
            status="classified", failures=[{"jobs": ["j"], "cause": c} for c in causes], lane=lane
        )
        return made

    base = row("flake", "pre-existing")
    both = row("flake", "flake", "pre-existing")
    flake = row("flake", "flake")
    real = row("real", "pre-existing", "pr")

    split.split_out_bad_base(apps, None)
    lanes = {r.pk: r.lane for r in CIFailureAssessment.objects.all()}
    assert lanes == {base.pk: "base", both.pk: "base", flake.pk: "flake", real.pk: "real"}

    split.fold_back(apps, None)
    assert set(CIFailureAssessment.objects.values_list("lane", flat=True)) == {"flake", "real"}
