from importlib import import_module

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError

automation = import_module("hosting.migrations.0009_automation")
guard = automation.guard
changed = automation.changed

# GLOB is case-sensitive, so the character class also keeps stored names upper-cased.
BAD_NAME = """(NEW.name = '' OR length(NEW.name) > 128 OR NEW.name GLOB '*[^A-Z0-9_]*'
    OR NEW.name GLOB '[0-9]*' OR NEW.name GLOB 'GITHUB_*')"""
# GitHub's 48 KB limit counts bytes; length() of a text value counts characters.
BAD_VALUE = """(length(CAST(NEW.value AS BLOB)) NOT BETWEEN 1 AND 49152 OR instr(NEW.value, char(0))
    OR typeof(NEW.value) != 'text')"""


def refuse_downgrade(apps, schema_editor):
    alias = schema_editor.connection.alias
    if apps.get_model("hosting", "ActionVariable").objects.using(alias).exists():
        raise IrreversibleError(
            "Cannot reverse 0031_actions_m7_variables while Actions variables exist; "
            "restore the pre-upgrade backup."
        )


class Migration(migrations.Migration):

    dependencies = [
        ("hosting", "0030_actions_m6_cache"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ActionVariable",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("name", models.CharField(max_length=128)),
                ("value", models.TextField()),
                ("version", models.PositiveIntegerField()),
                ("created_at", models.DateTimeField()),
                ("updated_at", models.DateTimeField()),
                (
                    "repo",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="hosting.repository",
                    ),
                ),
                (
                    "updated_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=("repo", "name"), name="action_variable_name"),
                    models.CheckConstraint(
                        condition=models.Q(("version__gte", 1)),
                        name="action_variable_version",
                    ),
                ],
            },
        ),
        # REPLACE could delete a same-named row without firing a delete; the count keeps GitHub's
        # 500-variable repository limit even for writers that skip the application check.
        guard(
            "action_variable_insert",
            "INSERT ON hosting_actionvariable",
            f"""
            EXISTS(SELECT 1 FROM hosting_actionvariable
                WHERE id=NEW.id OR (repo_id=NEW.repo_id AND name=NEW.name))
            OR (SELECT count(*) FROM hosting_actionvariable WHERE repo_id=NEW.repo_id) >= 500
            OR NEW.version != 1 OR NEW.updated_at != NEW.created_at
            OR {BAD_NAME} OR {BAD_VALUE}
            """,
        ),
        # A write replaces the value and raises the version by one; identity never changes.
        guard(
            "action_variable_update",
            "UPDATE ON hosting_actionvariable",
            changed("id repo_id name created_at")
            + f"""
            OR NEW.version != OLD.version + 1 OR NEW.updated_at < OLD.updated_at OR {BAD_VALUE}
            """,
        ),
        migrations.RunPython(migrations.RunPython.noop, refuse_downgrade),
    ]
