"""Keep private source consent history across policy and audience changes."""

from importlib import import_module

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError

automation = import_module("hosting.migrations.0009_automation")
guard = automation.guard
TABLE = "hosting_actionsourceapproval"

# The immutable policy and definition already bind the path, workflow commit and fingerprint.
CURRENT = """
    EXISTS(SELECT 1
        FROM hosting_repository s
        JOIN hosting_repository c ON c.id=NEW.consumer_repo_id
        JOIN hosting_repositorymode sm ON sm.repo_id=s.id
        JOIN hosting_repositorymode cm ON cm.repo_id=c.id
        JOIN auth_user so ON so.id=s.owner_id
        JOIN auth_user co ON co.id=c.owner_id
        JOIN hosting_actionpolicy p ON p.id=NEW.policy_id AND p.repo_id=c.id
        WHERE s.id=NEW.source_repo_id AND s.id!=c.id
        AND s.ready AND c.ready AND s.visibility='private' AND c.visibility='private'
        AND sm.mode='private' AND cm.mode='private' AND sm.move IS NULL AND cm.move IS NULL
        AND s.visibility_version=NEW.source_visibility_version AND sm.version=NEW.source_mode_version
        AND c.visibility_version=NEW.consumer_visibility_version AND cm.version=NEW.consumer_mode_version
        AND so.id=NEW.source_owner_id AND co.id=NEW.consumer_owner_id AND so.is_active AND co.is_active
        AND (so.id=co.id
            OR EXISTS(SELECT 1 FROM hosting_grant WHERE repo_id=c.id AND user_id=so.id)
            OR EXISTS(SELECT 1 FROM hosting_teammember tm JOIN hosting_team t ON tm.team_id=t.id
                WHERE t.repo_id=c.id AND tm.user_id=so.id))
        AND p.enabled AND NOT EXISTS(SELECT 1 FROM hosting_actionpolicy later
            WHERE later.repo_id=c.id AND later.path=p.path AND later.version>p.version))
"""

INSERT = f"""
    EXISTS(SELECT 1 FROM {TABLE} WHERE id=NEW.id)
    OR NEW.accepted_at IS NOT NULL OR NEW.revoked_at IS NOT NULL
    OR NEW.revoked_by_id IS NOT NULL OR NEW.revoked_from_id IS NOT NULL
    OR julianday(NEW.offered_at) IS NULL
    OR typeof(NEW.source_commit)!='text' OR {automation.bad_hex("source_commit", 40)}
    OR NOT {CURRENT}
"""

BINDING = """
    id source_repo_id consumer_repo_id source_owner_id consumer_owner_id
    source_visibility_version consumer_visibility_version source_mode_version consumer_mode_version
    policy_id source_commit offered_at
"""
UPDATE = f"""
    {automation.changed(BINDING)}
    OR OLD.revoked_at IS NOT NULL
    OR NOT (
        (OLD.accepted_at IS NULL AND julianday(NEW.accepted_at) IS NOT NULL
         AND NEW.accepted_at>=OLD.offered_at AND NEW.revoked_at IS NULL
         AND NEW.revoked_by_id IS NULL AND NEW.revoked_from_id IS NULL AND {CURRENT})
        OR (NEW.accepted_at IS OLD.accepted_at AND julianday(NEW.revoked_at) IS NOT NULL
            AND NEW.revoked_at>=coalesce(OLD.accepted_at, OLD.offered_at)
            AND EXISTS(SELECT 1 FROM hosting_repository r JOIN auth_user u ON u.id=r.owner_id
                WHERE r.id=NEW.revoked_from_id AND r.id IN (OLD.source_repo_id,OLD.consumer_repo_id)
                AND u.id=NEW.revoked_by_id AND u.is_active AND r.ready))
    )
"""


def refuse_downgrade(apps, schema_editor):
    alias = schema_editor.connection.alias
    if apps.get_model("hosting", "ActionSourceApproval").objects.using(alias).exists():
        raise IrreversibleError(
            "Cannot reverse 0051_actions_source_approvals while source approvals exist; "
            "restore the pre-upgrade backup."
        )


class Migration(migrations.Migration):
    dependencies = [
        ("hosting", "0050_actions_m5_artifact_dependencies"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ActionSourceApproval",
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
                ("source_visibility_version", models.PositiveBigIntegerField()),
                ("consumer_visibility_version", models.PositiveBigIntegerField()),
                ("source_mode_version", models.PositiveBigIntegerField()),
                ("consumer_mode_version", models.PositiveBigIntegerField()),
                ("source_commit", models.CharField(max_length=40)),
                ("offered_at", models.DateTimeField(auto_now_add=True)),
                ("accepted_at", models.DateTimeField(null=True)),
                ("revoked_at", models.DateTimeField(null=True)),
                (
                    "consumer_owner",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "consumer_repo",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="hosting.repository",
                    ),
                ),
                (
                    "policy",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="hosting.actionpolicy",
                    ),
                ),
                (
                    "revoked_by",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "revoked_from",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="hosting.repository",
                    ),
                ),
                (
                    "source_owner",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "source_repo",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="hosting.repository",
                    ),
                ),
            ],
        ),
        guard("action_source_insert", f"INSERT ON {TABLE}", INSERT),
        guard("action_source_update", f"UPDATE ON {TABLE}", UPDATE),
        guard("action_source_delete", f"DELETE ON {TABLE}"),
        migrations.RunPython(migrations.RunPython.noop, refuse_downgrade),
    ]
