"""M7f1: an environment's deployment receiver and the request ledger.

The receiver columns are added with ALTER TABLE, because AddField would remake
hosting_actionenvironment and hosting_actionenvironmentsnapshot and drop their guard and
revision triggers. Request and attempt rows follow the webhook ledger in 0010: the attempt owns
every state change, and a direct write can only stop a request that was never sent.
"""

from importlib import import_module

import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError

automation = import_module("hosting.migrations.0009_automation")
guard = automation.guard
changed = automation.changed
bad_hex = automation.bad_hex
snapshot_contents = import_module("hosting.migrations.0037_actions_environment_snapshot_contents")

ENVIRONMENT = "hosting_actionenvironment"
SNAPSHOT = "hosting_actionenvironmentsnapshot"
REQUEST = "hosting_actiondeploymentrequest"
ATTEMPT = "hosting_actiondeploymentattempt"
RECEIVER_COLUMNS = (
    ("receiver", "varchar(64) NULL"),
    ("receiver_generation", "integer unsigned NULL CHECK (receiver_generation >= 0)"),
    ("receiver_revision", "varchar(64) NULL"),
)
# All three receiver columns are set together. The name follows the destination file's rule
# (workflows.NAME), the generation its range, and the revision is an HMAC-SHA256 in hex.
BAD_RECEIVER = f"""((NEW.receiver IS NULL) != (NEW.receiver_generation IS NULL)
    OR (NEW.receiver IS NULL) != (NEW.receiver_revision IS NULL)
    OR (NEW.receiver IS NOT NULL AND (
        typeof(NEW.receiver) != 'text' OR instr(NEW.receiver, char(0))
        OR length(NEW.receiver) NOT BETWEEN 1 AND 32
        OR NEW.receiver NOT GLOB '[a-z0-9]*' OR NEW.receiver GLOB '*[^a-z0-9_-]*'
        OR typeof(NEW.receiver_generation) != 'integer'
        OR NEW.receiver_generation NOT BETWEEN 1 AND 2147483647
        OR typeof(NEW.receiver_revision) != 'text' OR {bad_hex("receiver_revision")})))"""
# A snapshot also records the environment's receiver at that revision.
SNAPSHOT_RECEIVER = """
    OR NOT EXISTS(SELECT 1 FROM hosting_actionenvironment e WHERE e.id=NEW.environment_pk
        AND e.receiver IS NEW.receiver AND e.receiver_generation IS NEW.receiver_generation
        AND e.receiver_revision IS NEW.receiver_revision)
"""
SNAPSHOT_TRIGGER = snapshot_contents.trigger
SNAPSHOT_BEFORE = snapshot_contents.BASE + snapshot_contents.CONTENTS

FINISHED = "('succeeded','failed','cancelled','skipped')"
# The deployment, its job, attempt and run, and the snapshot of the revision the job ran under.
SOURCE = f"""
    FROM hosting_actiondeployment d
    JOIN hosting_actionjob j ON j.id=d.job_id
    JOIN hosting_actionattempt a ON a.id=j.attempt_id
    JOIN hosting_repository r ON r.id=d.repo_id
    JOIN auth_user u ON u.id=r.owner_id
    JOIN hosting_actionenvironmentgate g ON g.id=d.gate_id
    JOIN {SNAPSHOT} s ON s.environment_pk=d.environment_pk AND s.revision=d.revision
    WHERE d.id=NEW.deployment_id
"""
# The job's own finished artifacts that are still stored.
ARTIFACTS = """
    FROM hosting_runartifact ra JOIN hosting_artifactreservation rs ON rs.id=ra.reservation_id
    WHERE rs.job_id=d.job_id AND rs.state='finalized' AND NOT ra.purged
"""
BODY_KEYS = "('artifacts','attempt','commit','deployment_id','environment','event','job','ref','repository','run_id')"
# The request is written in the transaction that ends the job as succeeded, before that update:
# the job is cleaning and its gate approved. Every field and every body value is copied from the
# deployment, its job and run, and the snapshot's receiver; the body lists exactly the job's
# stored artifacts.
REQUEST_INSERT = f"""
    EXISTS(SELECT 1 FROM {REQUEST} WHERE id=NEW.id OR deployment_id=NEW.deployment_id)
    OR NEW.state != 'pending' OR NEW.attempt_count != 0 OR NEW.reason != '' OR NEW.resolved_at IS NOT NULL
    OR NOT json_valid(NEW.body) OR json_type(NEW.body) != 'object'
    OR (SELECT count(*) FROM json_each(NEW.body)) != 10
    OR EXISTS(SELECT 1 FROM json_each(NEW.body) WHERE key NOT IN {BODY_KEYS})
    OR json_type(NEW.body, '$.repository') IS NOT 'object'
    OR (SELECT count(*) FROM json_each(NEW.body, '$.repository')) != 2
    OR json_type(NEW.body, '$.artifacts') IS NOT 'array'
    OR NOT EXISTS(SELECT 1 {SOURCE}
        AND d.repo_id=NEW.repo_id AND d.environment_pk=NEW.environment_pk
        AND d.environment_key=NEW.environment_key
        AND j.status='cleaning' AND g.status='approved'
        AND s.receiver=NEW.destination AND s.receiver_generation=NEW.destination_generation
        AND s.receiver_revision=NEW.destination_revision
        AND json_extract(NEW.body, '$.event') IS 'deployment.requested'
        AND json_type(NEW.body, '$.deployment_id') IS 'integer'
        AND json_extract(NEW.body, '$.deployment_id')=d.id
        AND json_type(NEW.body, '$.repository.id') IS 'integer'
        AND json_extract(NEW.body, '$.repository.id')=r.id
        AND json_extract(NEW.body, '$.repository.name') IS u.username || '/' || r.name
        AND json_extract(NEW.body, '$.environment') IS d.environment_name
        AND json_extract(NEW.body, '$.commit') IS d.sha
        AND json_extract(NEW.body, '$.ref') IS d.ref
        AND json_type(NEW.body, '$.run_id') IS 'integer' AND json_extract(NEW.body, '$.run_id')=a.run_id
        AND json_type(NEW.body, '$.attempt') IS 'integer'
        AND json_extract(NEW.body, '$.attempt')=a.attempt_number
        AND json_extract(NEW.body, '$.job') IS j.job_id
        AND (SELECT count(*) FROM json_each(NEW.body, '$.artifacts')) = (SELECT count(*) {ARTIFACTS})
        AND (SELECT count(DISTINCT CASE WHEN type='object' THEN json_extract(value, '$.name') END)
            FROM json_each(NEW.body, '$.artifacts'))
            = json_array_length(NEW.body, '$.artifacts')
        AND NOT EXISTS(SELECT 1 FROM json_each(NEW.body, '$.artifacts') e WHERE NOT EXISTS(
            SELECT 1 {ARTIFACTS}
            AND e.type = 'object' AND (SELECT count(*) FROM json_each(e.value)) = 3
            AND json_extract(e.value, '$.name') IS ra.filename
            AND json_extract(e.value, '$.digest') IS ra.sha256
            AND json_type(e.value, '$.size') IS 'integer' AND json_extract(e.value, '$.size')=ra.size))
    )
"""
# The attempt owns the transition. A direct write can only stop a request nobody sent.
REQUEST_UPDATE = f"""
    {changed("id repo_id deployment_id environment_pk environment_key destination destination_generation destination_revision body created_at")}
    OR NOT (
        (OLD.state='pending' AND NEW.state='sending' AND NEW.attempt_count=OLD.attempt_count+1
            AND NEW.reason=OLD.reason AND NEW.resolved_at IS NULL
            AND EXISTS(SELECT 1 FROM {ATTEMPT} WHERE request_id=OLD.id AND number=NEW.attempt_count
                AND outcome='sending'))
        OR (OLD.state='sending' AND NEW.attempt_count=OLD.attempt_count AND NEW.reason=OLD.reason
            AND EXISTS(SELECT 1 FROM {ATTEMPT} WHERE request_id=OLD.id AND number=OLD.attempt_count
                AND outcome!='sending' AND finished_at IS NOT NULL
                AND NEW.state=(CASE outcome WHEN 'accepted' THEN 'accepted' WHEN 'rejected' THEN 'rejected'
                    ELSE 'unresolved' END)
                AND NEW.resolved_at IS (CASE WHEN outcome IN ('accepted','rejected') THEN finished_at END)))
        OR (OLD.state='pending' AND NEW.state='stopped' AND OLD.attempt_count=0 AND NEW.attempt_count=0
            AND OLD.reason='' AND length(NEW.reason) BETWEEN 1 AND 64
            AND NEW.reason NOT GLOB '*[^a-z_]*' AND NEW.resolved_at IS NOT NULL)
    )
"""
ATTEMPT_INSERT = f"""
    EXISTS(SELECT 1 FROM {ATTEMPT} WHERE id=NEW.id OR (request_id=NEW.request_id AND number=NEW.number))
    OR NEW.outcome != 'sending' OR NEW.finished_at IS NOT NULL OR NEW.http_status IS NOT NULL
    OR NEW.number NOT BETWEEN 1 AND 4
    OR NOT EXISTS(SELECT 1 FROM {REQUEST} q
        JOIN hosting_actiondeployment d ON d.id=q.deployment_id
        JOIN hosting_actionjob j ON j.id=d.job_id
        WHERE q.id=NEW.request_id AND q.state='pending' AND q.attempt_count+1=NEW.number
        AND j.status='succeeded' AND j.published_at IS NOT NULL)
"""
# 2xx is accepted, a 4xx other than 408 or 429 rejected. Anything else the receiver answered
# (3xx, 408, 429, 5xx) is uncertain; a timeout, transport error or interruption has no status.
ATTEMPT_UPDATE = f"""
    {changed("id request_id number started_at")} OR OLD.outcome != 'sending' OR NEW.outcome = 'sending'
    OR NEW.finished_at IS NULL OR NEW.finished_at < NEW.started_at
    OR (NEW.http_status IS NOT NULL) != (NEW.outcome IN ('accepted','rejected','uncertain'))
    OR (NEW.outcome = 'accepted' AND NEW.http_status NOT BETWEEN 200 AND 299)
    OR (NEW.outcome = 'rejected' AND (NEW.http_status NOT BETWEEN 400 AND 499 OR NEW.http_status IN (408, 429)))
    OR (NEW.outcome = 'uncertain' AND NOT (NEW.http_status BETWEEN 300 AND 399
        OR NEW.http_status IN (408, 429) OR NEW.http_status BETWEEN 500 AND 599))
    OR NOT EXISTS(SELECT 1 FROM {REQUEST} WHERE id=NEW.request_id AND state='sending'
        AND attempt_count=NEW.number)
"""
# A job that ends with a receiver in its snapshot has a request exactly when it succeeded. The
# request is written first, so a success without one, or a request beside another ending, is a
# missed completion path.
RECEIVER_SNAPSHOT = f"""EXISTS(SELECT 1 FROM hosting_actiondeployment d
    JOIN {SNAPSHOT} s ON s.environment_pk=d.environment_pk AND s.revision=d.revision
    WHERE d.job_id=NEW.id AND s.receiver IS NOT NULL)"""
JOB_REQUEST = f"EXISTS(SELECT 1 FROM {REQUEST} q JOIN hosting_actiondeployment d ON d.id=q.deployment_id WHERE d.job_id=NEW.id)"
JOB_ENDING = f"""NEW.status IS NOT OLD.status AND (
    (NEW.status = 'succeeded' AND {RECEIVER_SNAPSHOT} AND NOT {JOB_REQUEST})
    OR (NEW.status != 'succeeded' AND {JOB_REQUEST}))"""


def add_columns(table):
    return migrations.RunSQL(
        [f'ALTER TABLE "{table}" ADD COLUMN "{name}" {kind}' for name, kind in RECEIVER_COLUMNS],
        reverse_sql=[f'ALTER TABLE "{table}" DROP COLUMN "{name}"' for name, _ in reversed(RECEIVER_COLUMNS)],
    )


def receiver_state(model):
    return [
        migrations.AddField(
            model_name=model,
            name="receiver",
            field=models.CharField(default=None, max_length=64, null=True),
        ),
        migrations.AddField(
            model_name=model,
            name="receiver_generation",
            field=models.PositiveIntegerField(default=None, null=True),
        ),
        migrations.AddField(
            model_name=model,
            name="receiver_revision",
            field=models.CharField(default=None, max_length=64, null=True),
        ),
    ]


def trigger(name, event, body):
    return f"CREATE TRIGGER {name} {event} BEGIN {body}; END"


def refuse_downgrade(apps, schema_editor):
    alias = schema_editor.connection.alias
    if (
        apps.get_model("hosting", "ActionDeploymentRequest").objects.using(alias).exists()
        or apps.get_model("hosting", "ActionEnvironment").objects.using(alias).filter(receiver__isnull=False).exists()
        or apps.get_model("hosting", "ActionEnvironmentSnapshot")
        .objects.using(alias)
        .filter(receiver__isnull=False)
        .exists()
    ):
        raise IrreversibleError(
            "Cannot reverse 0048_actions_m7_deployment_requests while deployment requests or "
            "environment receivers exist; restore the pre-upgrade backup."
        )


class Migration(migrations.Migration):

    dependencies = [
        ("hosting", "0047_artifact_content_type"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=receiver_state("actionenvironment") + receiver_state("actionenvironmentsnapshot"),
            database_operations=[add_columns(ENVIRONMENT), add_columns(SNAPSHOT)],
        ),
        guard("action_environment_receiver_insert", f"INSERT ON {ENVIRONMENT}", BAD_RECEIVER),
        guard("action_environment_receiver_update", f"UPDATE ON {ENVIRONMENT}", BAD_RECEIVER),
        migrations.RunSQL(
            [
                f"DROP TRIGGER {snapshot_contents.NAME}",
                SNAPSHOT_TRIGGER(SNAPSHOT_BEFORE + SNAPSHOT_RECEIVER),
            ],
            reverse_sql=[f"DROP TRIGGER {snapshot_contents.NAME}", SNAPSHOT_TRIGGER(SNAPSHOT_BEFORE)],
        ),
        migrations.CreateModel(
            name="ActionDeploymentRequest",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("environment_pk", models.PositiveBigIntegerField()),
                ("environment_key", models.CharField(max_length=255)),
                ("destination", models.CharField(max_length=64)),
                ("destination_generation", models.PositiveIntegerField()),
                ("destination_revision", models.CharField(max_length=64)),
                ("body", models.TextField()),
                ("state", models.CharField(default="pending", max_length=16)),
                ("attempt_count", models.PositiveSmallIntegerField(default=0)),
                ("reason", models.CharField(default="", max_length=64)),
                ("created_at", models.DateTimeField()),
                ("resolved_at", models.DateTimeField(null=True)),
                (
                    "deployment",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="request",
                        to="hosting.actiondeployment",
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
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["repo", "environment_key", "state", "id"],
                        name="hosting_act_repo_id_4a5d9d_idx",
                    )
                ],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(
                            ("state__in", ("pending", "sending", "accepted", "rejected", "unresolved", "stopped")),
                            ("attempt_count__lte", 4),
                        ),
                        name="valid_action_deployment_request",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="ActionDeploymentAttempt",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("number", models.PositiveSmallIntegerField()),
                ("started_at", models.DateTimeField()),
                ("finished_at", models.DateTimeField(null=True)),
                ("outcome", models.CharField(default="sending", max_length=12)),
                ("http_status", models.PositiveSmallIntegerField(null=True)),
                (
                    "request",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="attempts",
                        to="hosting.actiondeploymentrequest",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=("request", "number"), name="one_action_deployment_attempt"),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("number__range", (1, 4)),
                            (
                                "outcome__in",
                                ("sending", "accepted", "rejected", "uncertain", "timeout", "transport", "interrupted"),
                            ),
                        ),
                        name="valid_action_deployment_attempt",
                    ),
                ],
            },
        ),
        guard("action_deployment_request_insert", f"INSERT ON {REQUEST}", REQUEST_INSERT),
        guard("action_deployment_request_update", f"UPDATE ON {REQUEST}", REQUEST_UPDATE),
        guard("action_deployment_request_keep", f"DELETE ON {REQUEST}"),
        guard("action_deployment_attempt_insert", f"INSERT ON {ATTEMPT}", ATTEMPT_INSERT),
        migrations.RunSQL(
            [
                trigger(
                    "action_deployment_attempt_start",
                    f"AFTER INSERT ON {ATTEMPT}",
                    f"UPDATE {REQUEST} SET state='sending', attempt_count=NEW.number WHERE id=NEW.request_id",
                )
            ],
            reverse_sql="DROP TRIGGER action_deployment_attempt_start",
        ),
        guard("action_deployment_attempt_update", f"UPDATE ON {ATTEMPT}", ATTEMPT_UPDATE),
        migrations.RunSQL(
            [
                trigger(
                    "action_deployment_attempt_finish",
                    f"AFTER UPDATE ON {ATTEMPT}",
                    f"""UPDATE {REQUEST} SET
                        state=CASE NEW.outcome WHEN 'accepted' THEN 'accepted' WHEN 'rejected' THEN 'rejected'
                            ELSE 'unresolved' END,
                        resolved_at=CASE WHEN NEW.outcome IN ('accepted','rejected') THEN NEW.finished_at END
                        WHERE id=NEW.request_id""",
                )
            ],
            reverse_sql="DROP TRIGGER action_deployment_attempt_finish",
        ),
        guard("action_deployment_attempt_keep", f"DELETE ON {ATTEMPT}"),
        guard("action_job_deployment_request", "UPDATE OF status ON hosting_actionjob", JOB_ENDING),
        migrations.RunPython(migrations.RunPython.noop, refuse_downgrade),
    ]
