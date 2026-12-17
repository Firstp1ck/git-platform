"""M5c item 29: the artifacts a job downloaded from its own run, for partial rerun admission.

A new table, so no existing table is rebuilt and every earlier trigger stays as it was. Rows are
not backfilled: older downloads left no record, and listings or uploads cannot show what a job
actually read. The downgrade refuses while any row exists, because 0049 cannot hold that history.
"""

from importlib import import_module

import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError

automation = import_module("hosting.migrations.0009_automation")
guard = automation.guard

DEPENDENCY = "hosting_actionartifactdependency"
# The consumer is an executing job that ran itself, not a reused copy. The artifact is a
# finalized Actions upload, not purged, of a different job that ran in the same repository and
# run. An earlier producer is eligible only through its copy in this attempt.
DEPENDENCY_INSERT = f"""
    EXISTS(SELECT 1 FROM {DEPENDENCY}
        WHERE id=NEW.id OR (consumer_id=NEW.consumer_id AND artifact_id=NEW.artifact_id))
    OR NEW.created_at IS NULL
    OR NOT EXISTS(SELECT 1
        FROM hosting_actionjob c
        JOIN hosting_actionattempt ca ON ca.id=c.attempt_id
        JOIN hosting_runartifact ra ON ra.id=NEW.artifact_id
        JOIN hosting_artifactreservation rs ON rs.id=ra.reservation_id
        JOIN hosting_actionjob p ON p.id=rs.job_id
        JOIN hosting_actionattempt pa ON pa.id=p.attempt_id
        WHERE c.id=NEW.consumer_id
        AND c.reused_from_id IS NULL AND c.status IN ('leased','running','cleaning')
        AND ra.run_id IS NULL AND NOT ra.purged AND rs.state='finalized'
        AND rs.repo_id=c.repo_id AND p.repo_id=c.repo_id AND ca.repo_id=c.repo_id
        AND p.id!=c.id AND p.reused_from_id IS NULL
        AND pa.run_id=ca.run_id AND pa.attempt_number<=ca.attempt_number
        AND (pa.id=ca.id OR EXISTS(
            SELECT 1 FROM hosting_actionjob kept
            WHERE kept.attempt_id=ca.id AND kept.reused_from_id=p.id))
        AND pa.visibility_version=ca.visibility_version AND pa.mode_version=ca.mode_version)
"""


def refuse_downgrade(apps, schema_editor):
    alias = schema_editor.connection.alias
    if apps.get_model("hosting", "ActionArtifactDependency").objects.using(alias).exists():
        raise IrreversibleError(
            "Cannot reverse 0050_actions_m5_artifact_dependencies while artifact dependencies "
            "exist; restore the pre-upgrade backup."
        )


class Migration(migrations.Migration):
    dependencies = [
        ("hosting", "0049_actions_m7_deployment_reconciliation"),
    ]

    operations = [
        migrations.CreateModel(
            name="ActionArtifactDependency",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "artifact",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="hosting.runartifact",
                    ),
                ),
                (
                    "consumer",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="hosting.actionjob",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("consumer", "artifact"), name="one_action_artifact_dependency"
                    )
                ],
            },
        ),
        guard("action_artifact_dependency_insert", f"INSERT ON {DEPENDENCY}", DEPENDENCY_INSERT),
        guard("action_artifact_dependency_keep", f"UPDATE ON {DEPENDENCY}"),
        guard("action_artifact_dependency_delete", f"DELETE ON {DEPENDENCY}"),
        migrations.RunPython(migrations.RunPython.noop, refuse_downgrade),
    ]
