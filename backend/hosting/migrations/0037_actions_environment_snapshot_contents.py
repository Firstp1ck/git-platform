from django.db import migrations

NAME = "action_environment_snapshot_insert"
EVENT = "INSERT ON hosting_actionenvironmentsnapshot"
BASE = """
    EXISTS(SELECT 1 FROM hosting_actionenvironmentsnapshot
        WHERE id=NEW.id OR (environment_pk=NEW.environment_pk AND revision=NEW.revision))
    OR NOT EXISTS(SELECT 1 FROM hosting_actionenvironment
        WHERE id=NEW.environment_pk AND repo_id=NEW.repo_id AND version=NEW.revision)
    OR NOT json_valid(NEW.variables) OR json_type(NEW.variables) != 'object'
"""
# The snapshot holds exactly the environment's variables: as many entries as rows (so no extra or
# duplicate keys), and every row present with the same text value. Names are [A-Z0-9_], so they
# are safe inside a quoted JSON path.
CONTENTS = """
    OR (SELECT count(*) FROM json_each(NEW.variables))
        != (SELECT count(*) FROM hosting_actionenvironmentvariable WHERE environment_id=NEW.environment_pk)
    OR EXISTS(SELECT 1 FROM hosting_actionenvironmentvariable v WHERE v.environment_id=NEW.environment_pk
        AND (json_type(NEW.variables, '$."' || v.name || '"') IS NOT 'text'
            OR json_extract(NEW.variables, '$."' || v.name || '"') IS NOT v.value))
"""


def trigger(body):
    return f"CREATE TRIGGER {NAME} BEFORE {EVENT} WHEN {body} BEGIN SELECT RAISE(ABORT,'{NAME}'); END"


class Migration(migrations.Migration):

    dependencies = [("hosting", "0036_actions_m7_environment_variables")]

    operations = [
        migrations.RunSQL(
            [f"DROP TRIGGER {NAME}", trigger(BASE + CONTENTS)],
            reverse_sql=[f"DROP TRIGGER {NAME}", trigger(BASE)],
        )
    ]
