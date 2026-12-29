"""The 0099 backfill: rows classified before ``lane`` existed land in the right tab."""

from __future__ import annotations

from importlib import import_module

import pytest
from django.apps import apps

from franktheunicorn.core.models import CIFailureAssessment
from tests.factories import CIFailureAssessmentFactory

_MIGRATION = import_module("franktheunicorn.core.migrations.0099_cifailureassessment_lane")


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
