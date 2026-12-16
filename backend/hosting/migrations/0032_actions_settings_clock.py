from importlib import import_module

import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError

automation = import_module("hosting.migrations.0009_automation")
variables = import_module("hosting.migrations.0031_actions_m7_variables")
guard = automation.guard
changed = automation.changed

# A NUL ends the text that length() and GLOB see, and a BLOB passes the text checks unchanged.
BAD_NAME = f"""(typeof(NEW.name) != 'text' OR instr(NEW.name, char(0)) OR {variables.BAD_NAME})"""
BAD_VALUE = variables.BAD_VALUE
CLOCK = "(SELECT revision FROM hosting_actionsettingsclock WHERE repo_id=NEW.repo_id)"

OLD_INSERT = f"""
    EXISTS(SELECT 1 FROM hosting_actionvariable
        WHERE id=NEW.id OR (repo_id=NEW.repo_id AND name=NEW.name))
    OR (SELECT count(*) FROM hosting_actionvariable WHERE repo_id=NEW.repo_id) >= 500
    OR NEW.version != 1 OR NEW.updated_at != NEW.created_at
    OR {variables.BAD_NAME} OR {BAD_VALUE}
"""
OLD_UPDATE = changed("id repo_id name created_at") + f"""
    OR NEW.version != OLD.version + 1 OR NEW.updated_at < OLD.updated_at OR {BAD_VALUE}
"""
# A row's version is the clock's current revision, which only rises: a deleted row's version can
# never come back for a new row of the same name.
NEW_INSERT = f"""
    EXISTS(SELECT 1 FROM hosting_actionvariable
        WHERE id=NEW.id OR (repo_id=NEW.repo_id AND name=NEW.name))
    OR (SELECT count(*) FROM hosting_actionvariable WHERE repo_id=NEW.repo_id) >= 500
    OR NEW.version IS NOT {CLOCK} OR NEW.updated_at != NEW.created_at
    OR {BAD_NAME} OR {BAD_VALUE}
"""
NEW_UPDATE = changed("id repo_id name created_at") + f"""
    OR NEW.version IS NOT {CLOCK} OR NEW.version <= OLD.version
    OR NEW.updated_at < OLD.updated_at OR {BAD_VALUE}
"""


def trigger(name, event, condition):
    return f"CREATE TRIGGER {name} BEFORE {event} WHEN {condition} BEGIN SELECT RAISE(ABORT,'{name}'); END"


def replace(name, event, old, new):
    return migrations.RunSQL(
        [f"DROP TRIGGER {name}", trigger(name, event, new)],
        reverse_sql=[f"DROP TRIGGER {name}", trigger(name, event, old)],
    )


def start_clocks(apps, schema_editor):
    """Start each repository's clock above every version a variable there has had.

    A version counts writes to one name, so it never exceeds the repository's audited variable
    writes; deleted variables leave no row but keep their audit entries.
    """
    alias = schema_editor.connection.alias
    Variable = apps.get_model("hosting", "ActionVariable")
    Audit = apps.get_model("hosting", "Audit")
    Clock = apps.get_model("hosting", "ActionSettingsClock")
    revisions = {}
    for row in Variable.objects.using(alias).values("repo_id").annotate(top=models.Max("version")):
        revisions[row["repo_id"]] = row["top"]
    writes = (
        Audit.objects.using(alias)
        .filter(action__in=("Create Actions variable", "Update Actions variable"))
        .values("repo_id")
        .annotate(total=models.Count("id"))
    )
    for row in writes:
        revisions[row["repo_id"]] = max(revisions.get(row["repo_id"], 0), row["total"])
    Clock.objects.using(alias).bulk_create(
        Clock(repo_id=repo_id, revision=revision) for repo_id, revision in sorted(revisions.items()) if revision
    )


def refuse_downgrade(apps, schema_editor):
    alias = schema_editor.connection.alias
    if apps.get_model("hosting", "ActionVariable").objects.using(alias).exists():
        raise IrreversibleError(
            "Cannot reverse 0032_actions_settings_clock while Actions variables exist; "
            "restore the pre-upgrade backup."
        )


class Migration(migrations.Migration):

    dependencies = [
        ("hosting", "0031_actions_m7_variables"),
    ]

    operations = [
        migrations.CreateModel(
            name="ActionSettingsClock",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("revision", models.PositiveBigIntegerField()),
                (
                    "repo",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="hosting.repository",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("revision__gte", 1)),
                        name="action_settings_clock_revision",
                    ),
                ],
            },
        ),
        migrations.RunPython(start_clocks, migrations.RunPython.noop),
        guard(
            "action_settings_clock_insert",
            "INSERT ON hosting_actionsettingsclock",
            "EXISTS(SELECT 1 FROM hosting_actionsettingsclock WHERE id=NEW.id OR repo_id=NEW.repo_id)",
        ),
        guard(
            "action_settings_clock_update",
            "UPDATE ON hosting_actionsettingsclock",
            changed("id repo_id") + " OR NEW.revision <= OLD.revision",
        ),
        guard("action_settings_clock_keep", "DELETE ON hosting_actionsettingsclock"),
        replace("action_variable_insert", "INSERT ON hosting_actionvariable", OLD_INSERT, NEW_INSERT),
        replace("action_variable_update", "UPDATE ON hosting_actionvariable", OLD_UPDATE, NEW_UPDATE),
        migrations.RunPython(migrations.RunPython.noop, refuse_downgrade),
    ]
