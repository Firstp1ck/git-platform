from importlib import import_module

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError

automation = import_module("hosting.migrations.0009_automation")
clock = import_module("hosting.migrations.0032_actions_settings_clock")
guard = automation.guard
changed = automation.changed

LIMIT = 100
BYTES = 256 * 1024
SIZE = "length(CAST(name AS BLOB)) + length(CAST(value AS BLOB))"
NEW_SIZE = "(length(CAST(NEW.name AS BLOB)) + length(CAST(NEW.value AS BLOB)))"
TABLE = "hosting_actionenvironmentvariable"


def bump(row):
    """Advance the settings clock and give the environment that revision, after any write."""
    return f"""
    BEGIN
        UPDATE hosting_actionsettingsclock SET revision = revision + 1 WHERE repo_id = {row}.repo_id;
        UPDATE hosting_actionenvironment
            SET version = (SELECT revision FROM hosting_actionsettingsclock WHERE repo_id = {row}.repo_id)
            WHERE id = {row}.environment_id;
    END"""


def refuse_downgrade(apps, schema_editor):
    alias = schema_editor.connection.alias
    if (
        apps.get_model("hosting", "ActionEnvironmentVariable").objects.using(alias).exists()
        or apps.get_model("hosting", "ActionEnvironmentSnapshot").objects.using(alias).exists()
    ):
        raise IrreversibleError(
            "Cannot reverse 0036_actions_m7_environment_variables while environment variables or "
            "snapshots exist; restore the pre-upgrade backup."
        )


class Migration(migrations.Migration):

    dependencies = [
        ("hosting", "0035_actions_environment_decision_expiry"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ActionEnvironmentSnapshot",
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
                ("environment_pk", models.PositiveBigIntegerField()),
                ("revision", models.PositiveBigIntegerField()),
                ("variables", models.JSONField(default=dict)),
                ("created_at", models.DateTimeField()),
                (
                    "repo",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="hosting.repository",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("environment_pk", "revision"),
                        name="action_environment_snapshot",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="ActionEnvironmentVariable",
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
                ("created_at", models.DateTimeField()),
                ("updated_at", models.DateTimeField()),
                (
                    "environment",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="variables",
                        to="hosting.actionenvironment",
                    ),
                ),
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
                    models.UniqueConstraint(
                        fields=("environment", "name"),
                        name="action_environment_variable_name",
                    )
                ],
            },
        ),
        # Same name and value rules as repository variables; at most 100 per environment and
        # 256 KiB of names and values together.
        guard(
            "action_environment_variable_insert",
            f"INSERT ON {TABLE}",
            f"""
            EXISTS(SELECT 1 FROM {TABLE} WHERE id=NEW.id OR (environment_id=NEW.environment_id AND name=NEW.name))
            OR NOT EXISTS(SELECT 1 FROM hosting_actionenvironment WHERE id=NEW.environment_id AND repo_id=NEW.repo_id)
            OR {clock.BAD_NAME} OR {clock.BAD_VALUE} OR NEW.updated_at < NEW.created_at
            OR (SELECT count(*) FROM {TABLE} WHERE environment_id=NEW.environment_id) >= {LIMIT}
            OR (SELECT coalesce(sum({SIZE}), 0) FROM {TABLE} WHERE environment_id=NEW.environment_id)
                + {NEW_SIZE} > {BYTES}
            """,
        ),
        guard(
            "action_environment_variable_update",
            f"UPDATE ON {TABLE}",
            changed("id environment_id repo_id name created_at")
            + f"""
            OR {clock.BAD_VALUE} OR NEW.updated_at < OLD.updated_at
            OR (SELECT coalesce(sum({SIZE}), 0) FROM {TABLE} WHERE environment_id=NEW.environment_id AND id != OLD.id)
                + {NEW_SIZE} > {BYTES}
            """,
        ),
        migrations.RunSQL(
            [
                f"CREATE TRIGGER action_environment_variable_insert_revision AFTER INSERT ON {TABLE}" + bump("NEW"),
                f"CREATE TRIGGER action_environment_variable_update_revision AFTER UPDATE ON {TABLE}" + bump("NEW"),
                f"CREATE TRIGGER action_environment_variable_delete_revision AFTER DELETE ON {TABLE}" + bump("OLD"),
            ],
            reverse_sql=[
                "DROP TRIGGER action_environment_variable_insert_revision",
                "DROP TRIGGER action_environment_variable_update_revision",
                "DROP TRIGGER action_environment_variable_delete_revision",
            ],
        ),
        # A snapshot is taken once, at the environment's current revision, and never changes.
        guard(
            "action_environment_snapshot_insert",
            "INSERT ON hosting_actionenvironmentsnapshot",
            """
            EXISTS(SELECT 1 FROM hosting_actionenvironmentsnapshot
                WHERE id=NEW.id OR (environment_pk=NEW.environment_pk AND revision=NEW.revision))
            OR NOT EXISTS(SELECT 1 FROM hosting_actionenvironment
                WHERE id=NEW.environment_pk AND repo_id=NEW.repo_id AND version=NEW.revision)
            OR NOT json_valid(NEW.variables) OR json_type(NEW.variables) != 'object'
            """,
        ),
        guard("action_environment_snapshot_update", "UPDATE ON hosting_actionenvironmentsnapshot"),
        guard("action_environment_snapshot_keep", "DELETE ON hosting_actionenvironmentsnapshot"),
        migrations.RunPython(migrations.RunPython.noop, refuse_downgrade),
    ]
