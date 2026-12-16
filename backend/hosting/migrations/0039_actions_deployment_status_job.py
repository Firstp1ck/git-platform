from importlib import import_module

from django.db import migrations

guard = import_module("hosting.migrations.0009_automation").guard

TABLE = "hosting_actiondeployment"
STATUS = "hosting_actiondeploymentstatus"
NAME = "action_deployment_status_insert"
# 0038 checked the status's run against the deployment's run but never looked at the posting job,
# so a status could name one run and carry another run's job.
UNBOUND = f"""
EXISTS(SELECT 1 FROM {STATUS} WHERE id=NEW.id)
OR NOT EXISTS(
    SELECT 1 FROM {TABLE} d
    JOIN hosting_actionjob j ON j.id=d.job_id
    JOIN hosting_actionattempt a ON a.id=j.attempt_id
    WHERE d.id=NEW.deployment_id AND d.repo_id=NEW.repo_id
    AND a.run_id=NEW.run_id AND d.environment_name=NEW.environment
)
"""
# A posted status names a deployment of the posting job's run, and that deployment's environment.
# The run's jobs share its repository. Every status is posted by a job, so one without is refused.
BOUND = f"""
EXISTS(SELECT 1 FROM {STATUS} WHERE id=NEW.id)
OR NOT EXISTS(
    SELECT 1 FROM {TABLE} d
    JOIN hosting_actionjob j ON j.id=d.job_id
    JOIN hosting_actionattempt a ON a.id=j.attempt_id
    JOIN hosting_actionjob pj ON pj.id=NEW.job_id
    JOIN hosting_actionattempt pa ON pa.id=pj.attempt_id
    WHERE d.id=NEW.deployment_id AND d.repo_id=NEW.repo_id
    AND a.run_id=NEW.run_id AND d.environment_name=NEW.environment
    AND pa.run_id=NEW.run_id
)
"""


class Migration(migrations.Migration):
    dependencies = [("hosting", "0038_actions_m7_deployments")]

    operations = [
        migrations.RunSQL(
            [f"DROP TRIGGER {NAME}"],
            reverse_sql=f"CREATE TRIGGER {NAME} BEFORE INSERT ON {STATUS} WHEN {UNBOUND} "
            f"BEGIN SELECT RAISE(ABORT,'{NAME}'); END",
        ),
        guard(NAME, f"INSERT ON {STATUS}", BOUND),
    ]
