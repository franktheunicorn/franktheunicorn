from django.db import migrations, models


def split_out_bad_base(apps, schema_editor):  # type: ignore[no-untyped-def]
    """Move rows 0100 filed as ``flake`` to ``base`` when a finding is the base branch's."""
    assessment = apps.get_model("core", "CIFailureAssessment")
    for row in assessment.objects.filter(lane="flake").iterator():
        failures = [f for f in (row.failures or []) if isinstance(f, dict)]
        if any(f.get("cause") == "pre-existing" for f in failures):
            assessment.objects.filter(pk=row.pk).update(lane="base")


def fold_back(apps, schema_editor):  # type: ignore[no-untyped-def]
    apps.get_model("core", "CIFailureAssessment").objects.filter(lane="base").update(lane="flake")


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0100_cifailureassessment_lane"),
    ]

    operations = [
        migrations.AlterField(
            model_name="cifailureassessment",
            name="lane",
            field=models.CharField(
                blank=True,
                choices=[
                    ("real", "Real failure"),
                    ("flake", "Likely flake"),
                    ("base", "Failed on a bad base"),
                ],
                db_index=True,
                default="",
                max_length=10,
            ),
        ),
        migrations.RunPython(split_out_bad_base, fold_back),
    ]
