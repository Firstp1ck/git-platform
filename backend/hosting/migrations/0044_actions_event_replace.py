from importlib import import_module

from django.db import migrations

guard = import_module("hosting.migrations.0009_automation").guard

# SQLite REPLACE deletes a conflicting row without firing delete triggers. An event's identity
# decides whether a run is an untrusted fork run, so an existing event can never be replaced.
EXISTING = """EXISTS(SELECT 1 FROM hosting_actionevent WHERE id=NEW.id
    OR (repo_id=NEW.repo_id AND origin_op=NEW.origin_op AND occurrence=NEW.occurrence))"""


class Migration(migrations.Migration):

    dependencies = [("hosting", "0043_actions_m8_forks")]

    operations = [guard("action_event_insert", "INSERT ON hosting_actionevent", EXISTING)]
