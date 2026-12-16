from importlib import import_module

from django.db import migrations

secrets = import_module("hosting.migrations.0045_actions_m7_secrets")

# length() and GLOB stop at a NUL, so "k1\0ANYTHING" passed 0045's key ID checks.
OLD = "OR typeof(NEW.key_id) != 'text' OR NEW.key_id = ''"
NEW = "OR typeof(NEW.key_id) != 'text' OR instr(NEW.key_id, char(0)) OR NEW.key_id = ''"
BAD_CRYPTO = secrets.BAD_CRYPTO.replace(OLD, NEW)
assert BAD_CRYPTO != secrets.BAD_CRYPTO
TRIGGERS = (
    "action_secret_insert",
    "action_secret_update",
    "action_environment_secret_insert",
    "action_environment_secret_update",
)


def created(name):
    """0045's CREATE TRIGGER statement for `name`, so only the key ID check changes."""
    for operation in secrets.Migration.operations:
        sql = getattr(operation, "sql", None)
        if isinstance(sql, list) and sql[0].startswith(f"CREATE TRIGGER {name} BEFORE"):
            assert secrets.BAD_CRYPTO in sql[0]
            return sql[0]
    raise LookupError(name)


def replace(name):
    old = created(name)
    return migrations.RunSQL(
        [f"DROP TRIGGER {name}", old.replace(secrets.BAD_CRYPTO, BAD_CRYPTO)],
        reverse_sql=[f"DROP TRIGGER {name}", old],
    )


class Migration(migrations.Migration):

    dependencies = [
        ("hosting", "0045_actions_m7_secrets"),
    ]

    operations = [replace(name) for name in TRIGGERS]
