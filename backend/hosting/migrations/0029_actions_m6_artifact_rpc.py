from importlib import import_module

from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError

automation = import_module("hosting.migrations.0009_automation")
store = import_module("hosting.migrations.0027_actions_m6_artifact_store")
bad_hex = automation.bad_hex
changed = automation.changed


def _created(name):
    sql = [
        op.sql[0]
        for op in store.Migration.operations
        if isinstance(op, migrations.RunSQL) and op.reverse_sql == f"DROP TRIGGER {name}"
    ]
    if len(sql) != 1:
        raise RuntimeError(f"Missing reservation trigger {name}")
    return sql[0]


OLD_INSERT = _created("reservation_insert")
OLD_TRANSITION = _created("reservation_transition")

LIVE_NAME = """EXISTS(
                SELECT 1 FROM hosting_artifactreservation v
                JOIN hosting_actionjob vj ON vj.id=v.job_id
                JOIN hosting_actionjob nj ON nj.id=NEW.job_id
                WHERE vj.attempt_id=nj.attempt_id AND v.name=NEW.name AND (v.state='open' OR (
                    v.state='finalized' AND EXISTS(
                        SELECT 1 FROM hosting_runartifact a WHERE a.reservation_id=v.id AND NOT a.purged))))"""

# The name check spans the attempt's jobs, which a partial unique index cannot express, and a
# deleted artifact frees its name. REPLACE is still refused by the id and token checks.
NEW_INSERT = f"""CREATE TRIGGER reservation_insert BEFORE INSERT ON hosting_artifactreservation WHEN
            EXISTS(SELECT 1 FROM hosting_artifactreservation WHERE id=NEW.id OR token=NEW.token)
            OR {LIVE_NAME}
            OR NEW.state != 'open' OR NEW.closed_at IS NOT NULL OR {bad_hex('token', 32)}
            OR NEW.expires_at <= NEW.created_at OR NEW.name = '' OR instr(NEW.name, char(0))
            OR NEW.blocks != '[]'
            OR NOT EXISTS(SELECT 1 FROM hosting_actionjob j
                WHERE j.id=NEW.job_id AND j.repo_id=NEW.repo_id AND j.status='running')
         BEGIN SELECT RAISE(ABORT,'reservation_insert'); END"""

# An open reservation may only record blocks; leaving `open` keeps the old rules and the blocks.
NEW_TRANSITION = (
    "CREATE TRIGGER reservation_transition BEFORE UPDATE ON hosting_artifactreservation WHEN "
    + changed("id repo_id job_id name token max_size created_at expires_at")
    + """
            OR OLD.state != 'open'
            OR (NEW.state = 'open' AND (NEW.closed_at IS NOT NULL OR json_type(NEW.blocks) != 'array'))
            OR (NEW.state != 'open' AND (
                NEW.blocks IS NOT OLD.blocks OR NEW.state NOT IN ('finalized','abandoned') OR NEW.closed_at IS NULL
                OR (NEW.state='finalized' AND NOT EXISTS(
                    SELECT 1 FROM hosting_runartifact a WHERE a.reservation_id=NEW.id AND NOT a.purged))))
         BEGIN SELECT RAISE(ABORT,'reservation_transition'); END"""
)


# Under 0028 a name was unique per job, so two jobs of one attempt may hold the same name. An open
# upload among them could finalize after the upgrade and break the attempt-wide rule, so the
# upgrade waits for those uploads to finish or expire. Finished duplicates stay; listings show the
# newest of them.
OPEN_DUPLICATE = """SELECT r.id FROM hosting_artifactreservation r
    JOIN hosting_actionjob j ON j.id=r.job_id
    JOIN hosting_artifactreservation o ON o.name=r.name AND o.id!=r.id
    JOIN hosting_actionjob oj ON oj.id=o.job_id AND oj.attempt_id=j.attempt_id
    WHERE r.state='open' AND (o.state='open' OR (o.state='finalized' AND EXISTS(
        SELECT 1 FROM hosting_runartifact a WHERE a.reservation_id=o.id AND NOT a.purged)))
    LIMIT 1"""


def refuse_open_duplicates(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(OPEN_DUPLICATE)
        if cursor.fetchone() is not None:
            raise RuntimeError(
                "Cannot apply 0029_actions_m6_artifact_rpc while an open artifact upload shares its name "
                "with another upload or artifact of the same run attempt; drain the Actions workers and "
                "run reconcile_actions, then migrate again."
            )


def refuse_downgrade(apps, schema_editor):
    alias = schema_editor.connection.alias
    if apps.get_model("hosting", "ArtifactReservation").objects.using(alias).exists():
        raise IrreversibleError(
            "Cannot reverse 0029_actions_m6_artifact_rpc while artifact reservations exist; "
            "restore the pre-upgrade backup."
        )


class Migration(migrations.Migration):

    dependencies = [
        ("hosting", "0028_actions_m6_store_fixes"),
    ]

    operations = [
        migrations.RunPython(refuse_open_duplicates, migrations.RunPython.noop),
        migrations.RemoveConstraint(model_name="artifactreservation", name="reservation_name"),
        # A rebuild of hosting_artifactreservation would fail on artifact_binding, which names it.
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddField(
                    model_name="artifactreservation", name="blocks", field=models.JSONField(default=list)
                ),
            ],
            database_operations=[
                migrations.RunSQL(
                    """ALTER TABLE "hosting_artifactreservation" ADD COLUMN "blocks" text NOT NULL DEFAULT '[]'
                       CHECK ((JSON_VALID("blocks") OR "blocks" IS NULL))""",
                    reverse_sql='ALTER TABLE "hosting_artifactreservation" DROP COLUMN "blocks"',
                ),
            ],
        ),
        migrations.RunSQL(
            ["DROP TRIGGER reservation_insert", NEW_INSERT, "DROP TRIGGER reservation_transition", NEW_TRANSITION],
            reverse_sql=[
                "DROP TRIGGER reservation_insert",
                OLD_INSERT,
                "DROP TRIGGER reservation_transition",
                OLD_TRANSITION,
            ],
        ),
        migrations.RunPython(migrations.RunPython.noop, refuse_downgrade),
    ]
