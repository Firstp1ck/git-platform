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
REPO = "hosting_actionsecret"
ENV = "hosting_actionenvironmentsecret"
# AES-GCM adds a 16-byte tag to a value of 1 to 49152 bytes; key IDs are the key file's.
BAD_CRYPTO = """(typeof(NEW.nonce) != 'blob' OR length(NEW.nonce) != 12
    OR typeof(NEW.ciphertext) != 'blob' OR length(NEW.ciphertext) NOT BETWEEN 17 AND 49168
    OR typeof(NEW.key_id) != 'text' OR NEW.key_id = '' OR length(NEW.key_id) > 32
    OR NEW.key_id GLOB '*[^a-z0-9-]*')"""
# A key rotation keeps the version, the updater and the update time; a value write takes a new
# version, which a repository secret takes from the settings clock.
REWRAP_ONLY = "(NEW.updated_by_id IS NOT OLD.updated_by_id OR NEW.updated_at IS NOT OLD.updated_at)"


def bump_environment(row):
    """Advance the settings clock and give the environment that revision, like a variable write."""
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
        apps.get_model("hosting", "ActionSecret").objects.using(alias).exists()
        or apps.get_model("hosting", "ActionEnvironmentSecret").objects.using(alias).exists()
    ):
        raise IrreversibleError(
            "Cannot reverse 0045_actions_m7_secrets while Actions secrets exist; restore the pre-upgrade backup."
        )


class Migration(migrations.Migration):

    dependencies = [
        ("hosting", "0044_actions_event_replace"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ActionEnvironmentSecret",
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
                ("version", models.PositiveBigIntegerField()),
                ("key_id", models.CharField(max_length=32)),
                ("nonce", models.BinaryField(max_length=12)),
                ("ciphertext", models.BinaryField(max_length=49168)),
                ("created_at", models.DateTimeField()),
                ("updated_at", models.DateTimeField()),
                (
                    "environment",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="secrets",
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
                        name="action_environment_secret_name",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("version__gte", 1)),
                        name="action_environment_secret_version",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="ActionSecret",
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
                ("version", models.PositiveBigIntegerField()),
                ("key_id", models.CharField(max_length=32)),
                ("nonce", models.BinaryField(max_length=12)),
                ("ciphertext", models.BinaryField(max_length=49168)),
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
                    models.UniqueConstraint(
                        fields=("repo", "name"), name="action_secret_name"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("version__gte", 1)),
                        name="action_secret_version",
                    ),
                ],
            },
        ),
        guard(
            "action_secret_insert",
            f"INSERT ON {REPO}",
            f"""
            EXISTS(SELECT 1 FROM {REPO} WHERE id=NEW.id OR (repo_id=NEW.repo_id AND name=NEW.name))
            OR (SELECT count(*) FROM {REPO} WHERE repo_id=NEW.repo_id) >= {LIMIT}
            OR NEW.version IS NOT {clock.CLOCK} OR NEW.updated_at != NEW.created_at
            OR {clock.BAD_NAME} OR {BAD_CRYPTO}
            """,
        ),
        guard(
            "action_secret_update",
            f"UPDATE ON {REPO}",
            changed("id repo_id name created_at")
            + f"""
            OR {BAD_CRYPTO} OR NEW.updated_at < OLD.updated_at
            OR (NEW.version = OLD.version AND {REWRAP_ONLY})
            OR (NEW.version != OLD.version AND (NEW.version IS NOT {clock.CLOCK} OR NEW.version < OLD.version))
            """,
        ),
        # A delete advances the clock too, so the repository's revision names one set of secrets.
        migrations.RunSQL(
            [
                f"""CREATE TRIGGER action_secret_delete_revision AFTER DELETE ON {REPO}
                BEGIN
                    UPDATE hosting_actionsettingsclock SET revision = revision + 1 WHERE repo_id = OLD.repo_id;
                END"""
            ],
            reverse_sql=["DROP TRIGGER action_secret_delete_revision"],
        ),
        # The version an environment secret carries is the one the AFTER trigger gives the
        # environment: the clock's next revision.
        guard(
            "action_environment_secret_insert",
            f"INSERT ON {ENV}",
            f"""
            EXISTS(SELECT 1 FROM {ENV} WHERE id=NEW.id OR (environment_id=NEW.environment_id AND name=NEW.name))
            OR NOT EXISTS(SELECT 1 FROM hosting_actionenvironment WHERE id=NEW.environment_id AND repo_id=NEW.repo_id)
            OR (SELECT count(*) FROM {ENV} WHERE environment_id=NEW.environment_id) >= {LIMIT}
            OR NEW.version IS NOT {clock.CLOCK} + 1 OR NEW.updated_at != NEW.created_at
            OR {clock.BAD_NAME} OR {BAD_CRYPTO}
            """,
        ),
        guard(
            "action_environment_secret_update",
            f"UPDATE ON {ENV}",
            changed("id environment_id repo_id name created_at")
            + f"""
            OR {BAD_CRYPTO} OR NEW.updated_at < OLD.updated_at
            OR (NEW.version = OLD.version AND {REWRAP_ONLY})
            OR (NEW.version != OLD.version AND NEW.version IS NOT {clock.CLOCK} + 1)
            """,
        ),
        migrations.RunSQL(
            [
                f"CREATE TRIGGER action_environment_secret_insert_revision AFTER INSERT ON {ENV}"
                + bump_environment("NEW"),
                f"CREATE TRIGGER action_environment_secret_update_revision AFTER UPDATE ON {ENV} "
                "WHEN NEW.version != OLD.version" + bump_environment("NEW"),
                f"CREATE TRIGGER action_environment_secret_delete_revision AFTER DELETE ON {ENV}"
                + bump_environment("OLD"),
            ],
            reverse_sql=[
                "DROP TRIGGER action_environment_secret_insert_revision",
                "DROP TRIGGER action_environment_secret_update_revision",
                "DROP TRIGGER action_environment_secret_delete_revision",
            ],
        ),
        migrations.RunPython(migrations.RunPython.noop, refuse_downgrade),
    ]
