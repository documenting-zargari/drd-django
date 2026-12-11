import django.core.validators
from django.db import migrations, models


def seed_rlb(apps, schema_editor):
    Project = apps.get_model("projects", "Project")
    Project.objects.get_or_create(
        slug="rlb",
        defaults={
            "name": "Romani Language Database",
            "arango_db": "",
            "glottocode": "roma1329",
            "family": "Indo-European",
            "is_public": True,
        },
    )


class Migration(migrations.Migration):
    initial = True
    dependencies = []

    operations = [
        migrations.CreateModel(
            name="Project",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("slug", models.CharField(max_length=30, unique=True, validators=[django.core.validators.RegexValidator(
                    "^[a-z][a-z0-9-]{1,29}$",
                    "Lowercase letters, digits and '-', starting with a letter (2-30 characters).")])),
                ("name", models.CharField(max_length=100)),
                ("arango_db", models.CharField(blank=True, help_text="ArangoDB database name. Empty = settings.ARANGO_DB_NAME (the original Romani database).", max_length=64)),
                ("glottocode", models.CharField(blank=True, max_length=8)),
                ("family", models.CharField(blank=True, max_length=100)),
                ("latitude", models.FloatField(blank=True, null=True)),
                ("longitude", models.FloatField(blank=True, null=True)),
                ("description", models.TextField(blank=True)),
                ("is_public", models.BooleanField(default=False, help_text="Listed for everyone. Non-public projects are listed only for global admins and project members.")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={"ordering": ["pk"]},
        ),
        migrations.RunPython(seed_rlb, migrations.RunPython.noop),
    ]
