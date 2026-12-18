from importlib import import_module

import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError

automation = import_module("hosting.migrations.0009_automation")
artifacts = import_module("hosting.migrations.0017_run_artifacts")
guard = automation.guard
bad_hex = automation.bad_hex
changed = automation.changed


def _created(name):
    """The CREATE TRIGGER statement 0017 used for `name`."""
    sql = [
        op.sql[0]
        for op in artifacts.Migration.operations
        if isinstance(op, migrations.RunSQL) and op.reverse_sql == f"DROP TRIGGER {name}"
    ]
    if len(sql) != 1:
        raise RuntimeError(f"Missing artifact trigger {name}")
    return sql[0]


ARTIFACT_TRIGGERS = ("artifact_complete", "artifact_binding", "artifact_identity")
OLD = {name: _created(name) for name in ARTIFACT_TRIGGERS}

NATIVE_BINDING = """EXISTS (
                SELECT 1 FROM hosting_run r JOIN hosting_workflow w ON w.id=r.workflow_id,
                json_each(w.expanded) s
                WHERE r.id=NEW.run_id AND r.status='running' AND r.claim IS NOT NULL
                AND r.repo_id=w.repo_id AND json_extract(s.value,'$.name')=NEW.step
                AND json_extract(s.value,'$.artifact.filename')=NEW.filename
                AND json_extract(s.value,'$.artifact.space') IS NEW.space_id
                AND (NEW.space_id IS NULL OR EXISTS (
                    SELECT 1 FROM hosting_space p WHERE p.id=NEW.space_id AND p.repo_id=r.repo_id
                    AND NOT p.sealed AND p.version=json_extract(s.value,'$.artifact.version')
                ))
            )"""
if NATIVE_BINDING not in OLD["artifact_binding"]:
    raise RuntimeError("The native artifact binding changed")

# An Actions row binds to its open reservation while the job runs, takes the reserved name and
# stays within the reserved size. The REPLACE check keeps a second row from displacing the first.
NEW_BINDING = f"""CREATE TRIGGER artifact_binding BEFORE INSERT ON hosting_runartifact WHEN
            NEW.purged OR {bad_hex('sha256')}
            OR (NEW.reservation_id IS NULL AND NOT {NATIVE_BINDING})
            OR (NEW.reservation_id IS NOT NULL AND (
                NEW.run_id IS NOT NULL OR NEW.space_id IS NOT NULL OR NEW.step != ''
                OR EXISTS (SELECT 1 FROM hosting_runartifact a WHERE a.reservation_id=NEW.reservation_id)
                OR NOT EXISTS (
                    SELECT 1 FROM hosting_artifactreservation v JOIN hosting_actionjob j ON j.id=v.job_id
                    WHERE v.id=NEW.reservation_id AND v.state='open' AND v.name=NEW.filename
                    AND NEW.size <= v.max_size AND j.status='running' AND j.repo_id=v.repo_id
                )
            ))
         BEGIN SELECT RAISE(ABORT,'artifact_binding'); END"""

NEW_IDENTITY = (
    "CREATE TRIGGER artifact_identity BEFORE UPDATE ON hosting_runartifact WHEN "
    + changed("id run_id reservation_id step filename sha256 size space_id expires_at")
    + " OR OLD.purged OR NOT NEW.purged BEGIN SELECT RAISE(ABORT,'artifact_identity'); END"
)


def refuse_downgrade(apps, schema_editor):
    alias = schema_editor.connection.alias
    reservations = apps.get_model("hosting", "ArtifactReservation").objects.using(alias)
    stored = apps.get_model("hosting", "RunArtifact").objects.using(alias)
    if reservations.exists() or stored.filter(run__isnull=True).exists():
        raise IrreversibleError(
            "Cannot reverse 0027_actions_m6_artifact_store while Actions artifacts or reservations exist; "
            "restore the pre-upgrade backup."
        )


class Migration(migrations.Migration):

    dependencies = [
        ("hosting", "0026_actions_m5_reruns"),
    ]

    operations = [
        migrations.CreateModel(
            name="ArtifactReservation",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=120)),
                ("token", models.CharField(max_length=32, unique=True)),
                ("max_size", models.PositiveIntegerField()),
                (
                    "state",
                    models.CharField(
                        choices=[("open", "open"), ("finalized", "finalized"), ("abandoned", "abandoned")],
                        default="open",
                        max_length=16,
                    ),
                ),
                ("created_at", models.DateTimeField()),
                ("expires_at", models.DateTimeField()),
                ("closed_at", models.DateTimeField(null=True)),
                (
                    "job",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, related_name="+", to="hosting.actionjob"
                    ),
                ),
                (
                    "repo",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, related_name="+", to="hosting.repository"
                    ),
                ),
            ],
            options={
                "indexes": [models.Index(fields=["state", "expires_at"], name="hosting_art_state_8ab411_idx")],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("state__in", ("open", "finalized"))),
                        fields=("job", "name"),
                        name="reservation_name",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("max_size__gte", 1), ("max_size__lte", 8388608)),
                        name="reservation_size",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("state__in", ("open", "finalized", "abandoned"))),
                        name="reservation_state",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(("closed_at__isnull", True), ("state", "open")),
                            models.Q(models.Q(("state", "open"), _negated=True), ("closed_at__isnull", False)),
                            _connector="OR",
                        ),
                        name="reservation_closed",
                    ),
                ],
            },
        ),
        # Django rebuilds hosting_runartifact for the next three operations. The rename at the end
        # of a rebuild fails while another table's trigger names the table, and the rebuild drops
        # the table's own triggers, so all three 0017 triggers come off first and go back after.
        migrations.RunSQL(
            [f"DROP TRIGGER {name}" for name in ARTIFACT_TRIGGERS],
            reverse_sql=[OLD[name] for name in ARTIFACT_TRIGGERS],
        ),
        migrations.AlterField(
            model_name="runartifact",
            name="run",
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.PROTECT, to="hosting.run"),
        ),
        migrations.AddField(
            model_name="runartifact",
            name="reservation",
            field=models.OneToOneField(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="artifact",
                to="hosting.artifactreservation",
            ),
        ),
        migrations.AddConstraint(
            model_name="runartifact",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("reservation__isnull", True), ("run__isnull", False)),
                    models.Q(("reservation__isnull", False), ("run__isnull", True)),
                    _connector="OR",
                ),
                name="artifact_producer",
            ),
        ),
        migrations.RunSQL(
            [OLD["artifact_complete"], NEW_BINDING, NEW_IDENTITY],
            reverse_sql=[f"DROP TRIGGER {name}" for name in ARTIFACT_TRIGGERS],
        ),
        # REPLACE could delete a conflicting reservation without firing the delete guard.
        guard(
            "reservation_insert",
            "INSERT ON hosting_artifactreservation",
            f"""
            EXISTS(SELECT 1 FROM hosting_artifactreservation WHERE id=NEW.id OR token=NEW.token
                OR (job_id=NEW.job_id AND name=NEW.name AND state IN ('open','finalized')))
            OR NEW.state != 'open' OR NEW.closed_at IS NOT NULL OR {bad_hex('token', 32)}
            OR NEW.expires_at <= NEW.created_at OR NEW.name = '' OR instr(NEW.name, char(0))
            OR NOT EXISTS(SELECT 1 FROM hosting_actionjob j
                WHERE j.id=NEW.job_id AND j.repo_id=NEW.repo_id AND j.status='running')
            """,
        ),
        guard(
            "reservation_transition",
            "UPDATE ON hosting_artifactreservation",
            changed("id repo_id job_id name token max_size created_at expires_at")
            + """
            OR OLD.state != 'open' OR NEW.state NOT IN ('finalized','abandoned') OR NEW.closed_at IS NULL
            OR (NEW.state='finalized' AND NOT EXISTS(
                SELECT 1 FROM hosting_runartifact a WHERE a.reservation_id=NEW.id AND NOT a.purged))
            """,
        ),
        guard("reservation_keep", "DELETE ON hosting_artifactreservation"),
        migrations.RunPython(migrations.RunPython.noop, refuse_downgrade),
    ]
