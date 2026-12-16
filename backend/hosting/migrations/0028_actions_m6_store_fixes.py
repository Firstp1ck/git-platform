from importlib import import_module

from django.db import migrations

store = import_module("hosting.migrations.0027_actions_m6_artifact_store")

# SQLite REPLACE deletes a row whose primary key conflicts without firing delete triggers, so an
# insert that reuses an existing artifact id would displace that artifact. Refuse it for both
# producers.
OPENING = "CREATE TRIGGER artifact_binding BEFORE INSERT ON hosting_runartifact WHEN\n"
if not store.NEW_BINDING.startswith(OPENING):
    raise RuntimeError("The artifact binding changed")
BINDING = store.NEW_BINDING.replace(
    OPENING,
    OPENING + "            EXISTS (SELECT 1 FROM hosting_runartifact r WHERE r.id=NEW.id) OR\n",
    1,
)


class Migration(migrations.Migration):
    dependencies = [
        ("hosting", "0027_actions_m6_artifact_store"),
    ]

    operations = [
        migrations.RunSQL(
            ["DROP TRIGGER artifact_binding", BINDING],
            reverse_sql=["DROP TRIGGER artifact_binding", store.NEW_BINDING],
        ),
    ]
