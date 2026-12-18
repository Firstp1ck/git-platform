from django.db import migrations

# A delete consumes a revision: the clock moves past the deleted row's version, so any later row of
# that name, even one written outside the application, starts above every version the old row had.
BUMP = """CREATE TRIGGER action_variable_delete_clock AFTER DELETE ON hosting_actionvariable
BEGIN
    UPDATE hosting_actionsettingsclock SET revision = revision + 1 WHERE repo_id = OLD.repo_id;
END"""


class Migration(migrations.Migration):

    dependencies = [
        ("hosting", "0032_actions_settings_clock"),
    ]

    operations = [
        migrations.RunSQL([BUMP], reverse_sql="DROP TRIGGER action_variable_delete_clock"),
    ]
