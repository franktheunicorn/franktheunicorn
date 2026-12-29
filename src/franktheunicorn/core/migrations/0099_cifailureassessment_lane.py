from django.db import migrations, models

#: review.ci_failure.NOT_THE_PRS_CAUSES as it was when this migration was
#: written; a migration does not import the live rule.
_NOT_THE_PRS = {"flake", "pre-existing"}


def backfill_lane(apps, schema_editor):  # type: ignore[no-untyped-def]
    """Give every classified row the lane its stored findings put it in."""
    assessment = apps.get_model("core", "CIFailureAssessment")
    for row in assessment.objects.filter(status="classified").iterator():
        failures = [f for f in (row.failures or []) if isinstance(f, dict)]
        causes = {str(f.get("cause") or "unknown") for f in failures}
        lane = "flake" if causes and causes <= _NOT_THE_PRS else "real"
        assessment.objects.filter(pk=row.pk).update(lane=lane)


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0098_operatoraction_update_branch"),
    ]

    operations = [
        migrations.AddField(
            model_name="cifailureassessment",
            name="lane",
            field=models.CharField(
                blank=True,
                choices=[("real", "Real failure"), ("flake", "Likely flake")],
                db_index=True,
                default="",
                max_length=10,
            ),
        ),
        migrations.RunPython(backfill_lane, migrations.RunPython.noop),
    ]
