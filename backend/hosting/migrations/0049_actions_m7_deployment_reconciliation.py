"""M7f2: reconciling deployment requests with the receiver, and administrator resolution.

The check columns are added to the attempt table with ALTER TABLE, because AddField would remake
hosting_actiondeploymentattempt and drop the guards and triggers of 0048. This migration replaces
four of those triggers with versions that also admit the new transitions:

- a check records the receiver's latest answer about the last attempt of an unresolved request;
  `accepted` or `rejected` settles the request,
- after a check answered `absent` (404), one more attempt may be written, up to four, or the
  request stops unsent when its authority lapsed,
- after the fourth attempt, an administrator's resolution row settles the request.
"""

from importlib import import_module

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError

automation = import_module("hosting.migrations.0009_automation")
receivers = import_module("hosting.migrations.0048_actions_m7_deployment_requests")
guard = automation.guard
changed = automation.changed

REQUEST = receivers.REQUEST
ATTEMPT = receivers.ATTEMPT
RESOLUTION = "hosting_actiondeploymentresolution"
LIMIT = 4
CHECK_COLUMNS = (
    ("checks", "integer unsigned NOT NULL DEFAULT 0 CHECK (\"checks\" >= 0)"),
    ("checked_at", "datetime NULL"),
    ("check_outcome", "varchar(12) NOT NULL DEFAULT ''"),
    ("check_status", "smallint unsigned NULL CHECK (\"check_status\" >= 0)"),
)
CHECKS = "checks checked_at check_outcome check_status"


def latest(condition, request="OLD.id", number="OLD.attempt_count"):
    return f"EXISTS(SELECT 1 FROM {ATTEMPT} WHERE request_id={request} AND number={number} AND {condition})"


# 0048's transitions, plus: a resend after `absent`, a check that settles the request, a stop
# after `absent`, and an administrator's resolution after the last attempt.
REQUEST_UPDATE = f"""
    {changed("id repo_id deployment_id environment_pk environment_key destination destination_generation destination_revision body created_at")}
    OR NOT (
        (OLD.state='pending' AND NEW.state='sending' AND NEW.attempt_count=OLD.attempt_count+1
            AND NEW.reason=OLD.reason AND NEW.resolved_at IS NULL
            AND {latest("outcome='sending'", number="NEW.attempt_count")})
        OR (OLD.state='sending' AND NEW.attempt_count=OLD.attempt_count AND NEW.reason=OLD.reason
            AND EXISTS(SELECT 1 FROM {ATTEMPT} WHERE request_id=OLD.id AND number=OLD.attempt_count
                AND outcome!='sending' AND finished_at IS NOT NULL
                AND NEW.state=(CASE outcome WHEN 'accepted' THEN 'accepted' WHEN 'rejected' THEN 'rejected'
                    ELSE 'unresolved' END)
                AND NEW.resolved_at IS (CASE WHEN outcome IN ('accepted','rejected') THEN finished_at END)))
        OR (OLD.state='pending' AND NEW.state='stopped' AND OLD.attempt_count=0 AND NEW.attempt_count=0
            AND OLD.reason='' AND length(NEW.reason) BETWEEN 1 AND 64
            AND NEW.reason NOT GLOB '*[^a-z_]*' AND NEW.resolved_at IS NOT NULL)
        OR (OLD.state='unresolved' AND NEW.state='sending' AND NEW.attempt_count=OLD.attempt_count+1
            AND NEW.attempt_count <= {LIMIT} AND NEW.reason=OLD.reason AND NEW.resolved_at IS NULL
            AND {latest("check_outcome='absent'")}
            AND {latest("outcome='sending'", number="NEW.attempt_count")})
        OR (OLD.state='unresolved' AND NEW.state IN ('accepted','rejected')
            AND NEW.attempt_count=OLD.attempt_count AND NEW.reason=OLD.reason
            AND ({latest("check_outcome=NEW.state AND checked_at IS NEW.resolved_at")}
                OR (OLD.attempt_count={LIMIT} AND EXISTS(SELECT 1 FROM {RESOLUTION}
                    WHERE request_id=OLD.id AND state=NEW.state AND created_at IS NEW.resolved_at))))
        OR (OLD.state='unresolved' AND NEW.state='stopped' AND NEW.attempt_count=OLD.attempt_count
            AND OLD.reason='' AND length(NEW.reason) BETWEEN 1 AND 64
            AND NEW.reason NOT GLOB '*[^a-z_]*' AND NEW.resolved_at IS NOT NULL
            AND {latest("check_outcome='absent'")})
    )
"""
# A first attempt for a pending request, or the next one after the receiver answered `absent`.
ATTEMPT_INSERT = f"""
    EXISTS(SELECT 1 FROM {ATTEMPT} WHERE id=NEW.id OR (request_id=NEW.request_id AND number=NEW.number))
    OR NEW.outcome != 'sending' OR NEW.finished_at IS NOT NULL OR NEW.http_status IS NOT NULL
    OR NEW.number NOT BETWEEN 1 AND {LIMIT}
    OR NEW.checks != 0 OR NEW.checked_at IS NOT NULL OR NEW.check_outcome != '' OR NEW.check_status IS NOT NULL
    OR NOT EXISTS(SELECT 1 FROM {REQUEST} q
        JOIN hosting_actiondeployment d ON d.id=q.deployment_id
        JOIN hosting_actionjob j ON j.id=d.job_id
        WHERE q.id=NEW.request_id AND q.attempt_count+1=NEW.number
        AND j.status='succeeded' AND j.published_at IS NOT NULL
        AND (q.state='pending'
            OR (q.state='unresolved' AND {latest("check_outcome='absent'", request="q.id", number="q.attempt_count")})))
"""
# What 0048 accepts as an attempt's result, unchanged.
FINISH = """(
    NEW.finished_at IS NOT NULL AND NEW.finished_at >= NEW.started_at
    AND (NEW.http_status IS NOT NULL) = (NEW.outcome IN ('accepted','rejected','uncertain'))
    AND NOT (NEW.outcome = 'accepted' AND NEW.http_status NOT BETWEEN 200 AND 299)
    AND NOT (NEW.outcome = 'rejected' AND (NEW.http_status NOT BETWEEN 400 AND 499 OR NEW.http_status IN (408, 429)))
    AND NOT (NEW.outcome = 'uncertain' AND NOT (NEW.http_status BETWEEN 300 AND 399
        OR NEW.http_status IN (408, 429) OR NEW.http_status BETWEEN 500 AND 599)))"""
# 200 with a state settles; 404 is absent; a 200 without a readable state is invalid; any other
# status is uncertain; a timeout or transport error has no status.
CHECK = """(
    NEW.checks = OLD.checks + 1 AND NEW.checked_at IS NOT NULL AND NEW.checked_at >= OLD.finished_at
    AND (OLD.checked_at IS NULL OR NEW.checked_at >= OLD.checked_at)
    AND CASE NEW.check_outcome
        WHEN 'accepted' THEN NEW.check_status IS 200
        WHEN 'rejected' THEN NEW.check_status IS 200
        WHEN 'invalid' THEN NEW.check_status IS 200
        WHEN 'absent' THEN NEW.check_status IS 404
        WHEN 'uncertain' THEN typeof(NEW.check_status) = 'integer'
            AND NEW.check_status BETWEEN 201 AND 599 AND NEW.check_status != 404
        WHEN 'timeout' THEN NEW.check_status IS NULL
        WHEN 'transport' THEN NEW.check_status IS NULL
        ELSE 0 END)"""
ATTEMPT_UPDATE = f"""
    {changed("id request_id number started_at")}
    OR NOT (
        (OLD.outcome = 'sending' AND NEW.outcome != 'sending' AND {FINISH} AND NOT ({changed(CHECKS)})
            AND EXISTS(SELECT 1 FROM {REQUEST} WHERE id=NEW.request_id AND state='sending'
                AND attempt_count=NEW.number))
        OR (OLD.outcome NOT IN ('sending','accepted','rejected')
            AND NOT ({changed("outcome finished_at http_status")}) AND {CHECK}
            AND EXISTS(SELECT 1 FROM {REQUEST} WHERE id=NEW.request_id AND state='unresolved'
                AND attempt_count=NEW.number))
    )
"""
RESOLUTION_INSERT = f"""
    EXISTS(SELECT 1 FROM {RESOLUTION} WHERE id=NEW.id OR request_id=NEW.request_id)
    OR NEW.state NOT IN ('accepted','rejected')
    OR typeof(NEW.comment) != 'text' OR length(NEW.comment) NOT BETWEEN 1 AND 1000 OR instr(NEW.comment, char(0))
    OR NOT EXISTS(SELECT 1 FROM auth_user WHERE id=NEW.actor_id AND is_active)
    OR NOT EXISTS(SELECT 1 FROM {REQUEST} q WHERE q.id=NEW.request_id AND q.state='unresolved'
        AND q.attempt_count={LIMIT}
        AND {latest("outcome != 'sending' AND finished_at IS NOT NULL", request="q.id", number="q.attempt_count")})
"""


def trigger(name, event, body):
    return f"CREATE TRIGGER {name} {event} BEGIN {body}; END"


def guarded(name, event, condition):
    return f"CREATE TRIGGER {name} BEFORE {event} WHEN {condition} BEGIN SELECT RAISE(ABORT,'{name}'); END"


def replace(name, new, old):
    return migrations.RunSQL([f"DROP TRIGGER {name}", new], reverse_sql=[f"DROP TRIGGER {name}", old])


# Byte for byte the body 0048 created, so a downgrade restores the trigger it had.
SETTLE = f"""UPDATE {REQUEST} SET
                        state=CASE NEW.outcome WHEN 'accepted' THEN 'accepted' WHEN 'rejected' THEN 'rejected'
                            ELSE 'unresolved' END,
                        resolved_at=CASE WHEN NEW.outcome IN ('accepted','rejected') THEN NEW.finished_at END
                        WHERE id=NEW.request_id"""


def refuse_downgrade(apps, schema_editor):
    alias = schema_editor.connection.alias
    if (
        apps.get_model("hosting", "ActionDeploymentResolution").objects.using(alias).exists()
        or apps.get_model("hosting", "ActionDeploymentAttempt").objects.using(alias).filter(checks__gt=0).exists()
    ):
        raise IrreversibleError(
            "Cannot reverse 0049_actions_m7_deployment_reconciliation after a receiver check or an "
            "administrator resolution; restore the pre-upgrade backup."
        )


class Migration(migrations.Migration):

    dependencies = [
        ("hosting", "0048_actions_m7_deployment_requests"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddField(
                    model_name="actiondeploymentattempt",
                    name="checks",
                    field=models.PositiveIntegerField(default=0),
                ),
                migrations.AddField(
                    model_name="actiondeploymentattempt",
                    name="checked_at",
                    field=models.DateTimeField(null=True),
                ),
                migrations.AddField(
                    model_name="actiondeploymentattempt",
                    name="check_outcome",
                    field=models.CharField(default="", max_length=12),
                ),
                migrations.AddField(
                    model_name="actiondeploymentattempt",
                    name="check_status",
                    field=models.PositiveSmallIntegerField(null=True),
                ),
            ],
            database_operations=[
                migrations.RunSQL(
                    [f'ALTER TABLE "{ATTEMPT}" ADD COLUMN "{name}" {kind}' for name, kind in CHECK_COLUMNS],
                    reverse_sql=[f'ALTER TABLE "{ATTEMPT}" DROP COLUMN "{name}"' for name, _ in reversed(CHECK_COLUMNS)],
                ),
            ],
        ),
        migrations.CreateModel(
            name="ActionDeploymentResolution",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("state", models.CharField(max_length=16)),
                ("comment", models.CharField(max_length=1000)),
                ("created_at", models.DateTimeField()),
                (
                    "actor",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "request",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="resolution",
                        to="hosting.actiondeploymentrequest",
                    ),
                ),
            ],
        ),
        replace(
            "action_deployment_request_update",
            guarded("action_deployment_request_update", f"UPDATE ON {REQUEST}", REQUEST_UPDATE),
            guarded("action_deployment_request_update", f"UPDATE ON {REQUEST}", receivers.REQUEST_UPDATE),
        ),
        replace(
            "action_deployment_attempt_insert",
            guarded("action_deployment_attempt_insert", f"INSERT ON {ATTEMPT}", ATTEMPT_INSERT),
            guarded("action_deployment_attempt_insert", f"INSERT ON {ATTEMPT}", receivers.ATTEMPT_INSERT),
        ),
        replace(
            "action_deployment_attempt_update",
            guarded("action_deployment_attempt_update", f"UPDATE ON {ATTEMPT}", ATTEMPT_UPDATE),
            guarded("action_deployment_attempt_update", f"UPDATE ON {ATTEMPT}", receivers.ATTEMPT_UPDATE),
        ),
        # Only the end of a send settles from the attempt's outcome; a later check must not.
        replace(
            "action_deployment_attempt_finish",
            trigger(
                "action_deployment_attempt_finish",
                f"AFTER UPDATE OF outcome ON {ATTEMPT} WHEN OLD.outcome = 'sending'",
                SETTLE,
            ),
            trigger("action_deployment_attempt_finish", f"AFTER UPDATE ON {ATTEMPT}", SETTLE),
        ),
        migrations.RunSQL(
            [
                trigger(
                    "action_deployment_attempt_check",
                    f"AFTER UPDATE OF check_outcome ON {ATTEMPT} WHEN NEW.check_outcome IN ('accepted','rejected')",
                    f"UPDATE {REQUEST} SET state=NEW.check_outcome, resolved_at=NEW.checked_at WHERE id=NEW.request_id",
                )
            ],
            reverse_sql="DROP TRIGGER action_deployment_attempt_check",
        ),
        guard("action_deployment_resolution_insert", f"INSERT ON {RESOLUTION}", RESOLUTION_INSERT),
        guard("action_deployment_resolution_keep", f"UPDATE ON {RESOLUTION}"),
        guard("action_deployment_resolution_delete", f"DELETE ON {RESOLUTION}"),
        migrations.RunSQL(
            [
                trigger(
                    "action_deployment_resolution_settle",
                    f"AFTER INSERT ON {RESOLUTION}",
                    f"UPDATE {REQUEST} SET state=NEW.state, resolved_at=NEW.created_at WHERE id=NEW.request_id",
                )
            ],
            reverse_sql="DROP TRIGGER action_deployment_resolution_settle",
        ),
        migrations.RunPython(migrations.RunPython.noop, refuse_downgrade),
    ]
