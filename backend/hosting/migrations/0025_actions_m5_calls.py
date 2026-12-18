from importlib import import_module

import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError

automation = import_module("hosting.migrations.0009_automation")
guard = automation.guard


def refuse_downgrade(apps, schema_editor):
    alias = schema_editor.connection.alias
    if apps.get_model("hosting", "ActionCallInstance").objects.using(alias).exists():
        raise IrreversibleError(
            "Cannot reverse 0025_actions_m5_calls while ActionCallInstance rows exist; "
            "restore the pre-upgrade backup."
        )


def call_guards():
    # SQLite REPLACE can delete a conflicting row without firing delete triggers.
    yield guard(
        "actions_insert_actioncallinstance",
        "INSERT ON hosting_actioncallinstance",
        """
        EXISTS(SELECT 1 FROM hosting_actioncallinstance c WHERE c.id=NEW.id
               OR (c.attempt_id=NEW.attempt_id AND c.call_path=NEW.call_path))
        """,
    )
    yield guard("actions_keep_actioncallinstance", "DELETE ON hosting_actioncallinstance")
    yield guard("action_call_instance_immutable", "UPDATE ON hosting_actioncallinstance")
    # An instance names a call of its attempt's graph; only a running call carries inputs.
    yield guard(
        "action_call_instance_append",
        "INSERT ON hosting_actioncallinstance",
        """
        NOT EXISTS(SELECT 1 FROM hosting_actionattemptgraph g WHERE g.attempt_id=NEW.attempt_id
                   AND EXISTS(SELECT 1 FROM json_each(g.contexts, '$._calls') c WHERE c.key=NEW.call_path))
        OR json_type(NEW.inputs) != 'object'
        OR (NEW.run = 0 AND NEW.inputs != '{}')
        OR length(NEW.reason) < 1
        """,
    )


class Migration(migrations.Migration):

    dependencies = [
        ("hosting", "0024_actions_m5_concurrency"),
    ]

    operations = [
        migrations.CreateModel(
            name="ActionCallInstance",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("call_path", models.CharField(max_length=128)),
                ("run", models.BooleanField()),
                ("inputs", models.JSONField(default=dict)),
                ("reason", models.CharField(max_length=64)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "attempt",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="call_instances",
                        to="hosting.actionattempt",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("attempt", "call_path"), name="action_call_instance_identity"
                    )
                ],
            },
        ),
        *call_guards(),
        migrations.RunPython(migrations.RunPython.noop, refuse_downgrade),
    ]
