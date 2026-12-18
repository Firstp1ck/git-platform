from importlib import import_module

from django.db import migrations

automation = import_module("hosting.migrations.0009_automation")
m7b = import_module("hosting.migrations.0034_actions_m7_environments")
changed = automation.changed

NAME = "action_environment_gate_update"
EVENT = "UPDATE ON hosting_actionenvironmentgate"
BINDING = changed(
    "id job_id repo_id environment_pk environment_name revision needs_review release_at expires_at digest created_at"
)


def condition(decision_window):
    return (
        BINDING
        + f"""
        OR NOT (
            (NEW.status = OLD.status AND NOT ({m7b.DECISION}))
            OR (OLD.status = 'pending' AND NEW.status IN ('approved', 'rejected')
                AND OLD.decided_by_id IS NULL AND NEW.decided_by_id IS NOT NULL
                AND NEW.decided_at IS NOT NULL{decision_window} AND length(NEW.comment) <= 1000
                AND NOT {m7b.STARTER})
            OR (OLD.status = 'pending' AND NEW.status IN ('expired', 'invalidated') AND NOT ({m7b.DECISION}))
            OR (OLD.status = 'approved' AND NEW.status = 'invalidated' AND NOT ({m7b.DECISION}))
        )
        """
    )


def trigger(body):
    return f"CREATE TRIGGER {NAME} BEFORE {EVENT} WHEN {body} BEGIN SELECT RAISE(ABORT,'{NAME}'); END"


# A decision counts only before the gate expires, so the 30-day limit does not depend on the
# reconciler running first.
OLD = condition("")
NEW = condition(" AND NEW.decided_at >= OLD.created_at AND NEW.decided_at < OLD.expires_at")


class Migration(migrations.Migration):

    dependencies = [("hosting", "0034_actions_m7_environments")]

    operations = [
        migrations.RunSQL(
            [f"DROP TRIGGER {NAME}", trigger(NEW)],
            reverse_sql=[f"DROP TRIGGER {NAME}", trigger(OLD)],
        )
    ]
