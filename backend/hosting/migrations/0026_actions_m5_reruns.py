from importlib import import_module

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError

automation = import_module("hosting.migrations.0009_automation")
guard = automation.guard
bad_hex = automation.bad_hex

JOB_BASE = f"""
        NOT EXISTS(SELECT 1 FROM hosting_actionattempt a WHERE a.id=NEW.attempt_id AND a.repo_id=NEW.repo_id)
        OR NOT EXISTS(SELECT 1 FROM hosting_actionpool p WHERE p.id=NEW.pool_id AND p.policy_revision=NEW.pool_policy_revision)
        OR {bad_hex('pool_policy_revision', 64)}
        OR {bad_hex('job_digest', 64)}
        OR json_type(NEW.plan) != 'object'
"""

OLD_JOB_APPEND = (
    "CREATE TRIGGER action_job_append BEFORE INSERT ON hosting_actionjob WHEN "
    + JOB_BASE
    + """
        OR NEW.status NOT IN ('waiting', 'skipped')
        OR NEW.published_at IS NOT NULL
         BEGIN SELECT RAISE(ABORT,'action_job_append'); END"""
)

# A reused row copies a finished row of an earlier attempt of the same run: same identity, plan
# digest, terminal status, conclusion and publication. Every other row starts unpublished.
NEW_JOB_APPEND = (
    "CREATE TRIGGER action_job_append BEFORE INSERT ON hosting_actionjob WHEN "
    + JOB_BASE
    + """
        OR (NEW.reused_from_id IS NULL AND (NEW.status NOT IN ('waiting', 'skipped') OR NEW.published_at IS NOT NULL))
        OR (NEW.reused_from_id IS NOT NULL AND NOT EXISTS(
            SELECT 1 FROM hosting_actionjob s
            JOIN hosting_actionattempt sa ON sa.id=s.attempt_id
            JOIN hosting_actionattempt na ON na.id=NEW.attempt_id
            WHERE s.id=NEW.reused_from_id AND sa.run_id=na.run_id AND sa.attempt_number < na.attempt_number
              AND s.call_path=NEW.call_path AND s.job_id=NEW.job_id AND s.matrix_key=NEW.matrix_key
              AND s.job_digest=NEW.job_digest AND s.status=NEW.status AND s.conclusion=NEW.conclusion
              AND s.status IN ('succeeded', 'failed', 'cancelled', 'skipped')
              AND s.published_at IS NEW.published_at AND NEW.finished_at IS NOT NULL))
         BEGIN SELECT RAISE(ABORT,'action_job_append'); END"""
)


def refuse_downgrade(apps, schema_editor):
    alias = schema_editor.connection.alias
    attempts = apps.get_model("hosting", "ActionAttempt").objects.using(alias)
    jobs = apps.get_model("hosting", "ActionJob").objects.using(alias)
    if attempts.filter(event_actor__isnull=False).exists() or jobs.filter(reused_from__isnull=False).exists():
        raise IrreversibleError(
            "Cannot reverse 0026_actions_m5_reruns while partial reruns exist; restore the pre-upgrade backup."
        )


class Migration(migrations.Migration):

    dependencies = [
        ("hosting", "0025_actions_m5_calls"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        # Django removes a foreign key on SQLite by rebuilding the table, and the rename that ends
        # the rebuild fails on the triggers of other tables that name it (and would drop the
        # table's own triggers). The columns are therefore added and dropped in place.
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddField(
                    model_name="actionattempt",
                    name="event_actor",
                    field=models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                migrations.AddField(
                    model_name="actionjob",
                    name="reused_from",
                    field=models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="hosting.actionjob",
                    ),
                ),
            ],
            database_operations=[
                migrations.RunSQL(
                    [
                        'ALTER TABLE "hosting_actionattempt" ADD COLUMN "event_actor_id" integer NULL'
                        ' REFERENCES "auth_user" ("id") DEFERRABLE INITIALLY DEFERRED',
                        'CREATE INDEX "hosting_actionattempt_event_actor_id_a387f34c"'
                        ' ON "hosting_actionattempt" ("event_actor_id")',
                        'ALTER TABLE "hosting_actionjob" ADD COLUMN "reused_from_id" bigint NULL'
                        ' REFERENCES "hosting_actionjob" ("id") DEFERRABLE INITIALLY DEFERRED',
                        'CREATE INDEX "hosting_actionjob_reused_from_id_36ac3fd5"'
                        ' ON "hosting_actionjob" ("reused_from_id")',
                    ],
                    reverse_sql=[
                        'DROP INDEX "hosting_actionjob_reused_from_id_36ac3fd5"',
                        'ALTER TABLE "hosting_actionjob" DROP COLUMN "reused_from_id"',
                        'DROP INDEX "hosting_actionattempt_event_actor_id_a387f34c"',
                        'ALTER TABLE "hosting_actionattempt" DROP COLUMN "event_actor_id"',
                    ],
                ),
            ],
        ),
        migrations.RunSQL(
            ["DROP TRIGGER action_job_append", NEW_JOB_APPEND],
            reverse_sql=["DROP TRIGGER action_job_append", OLD_JOB_APPEND],
        ),
        guard(
            "action_attempt_event_actor_immutable",
            "UPDATE ON hosting_actionattempt",
            "NEW.event_actor_id IS NOT OLD.event_actor_id",
        ),
        # Reused rows are finished copies; nothing may change them afterwards.
        guard(
            "action_job_reused_immutable",
            "UPDATE ON hosting_actionjob",
            "NEW.reused_from_id IS NOT OLD.reused_from_id OR OLD.reused_from_id IS NOT NULL",
        ),
        migrations.RunPython(migrations.RunPython.noop, refuse_downgrade),
    ]
