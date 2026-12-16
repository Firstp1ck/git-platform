from importlib import import_module

from django.db import migrations

previous = import_module("hosting.migrations.0040_actions_m8_requirements")

NAMES = ("actions_requirements_insert", "actions_requirements_update")
JOB = "json_extract(e.value, '$.job')"
# The character set alone admitted IDs the parser rejects. Each slash-separated segment must be
# non-empty and start with a letter or underscore, as `requirements.JOB_KEY` requires.
GRAMMAR = f"""
                OR substr({JOB}, 1, 1) GLOB '[0-9]' OR substr({JOB}, 1, 1) IN ('-', '/')
                OR substr({JOB}, -1) = '/' OR instr({JOB}, '//')
                OR {JOB} GLOB '*/[0-9]*' OR instr({JOB}, '/-')"""
ANCHOR = f"OR {JOB} GLOB '*[^A-Za-z0-9_/-]*'"


def old_sql():
    return {op.sql[0].split()[2]: op.sql[0] for op in previous.guards() if op.sql[0].split()[2] in NAMES}


def operations():
    for name, sql in old_sql().items():
        assert ANCHOR in sql
        yield migrations.RunSQL(
            [f"DROP TRIGGER {name}", sql.replace(ANCHOR, ANCHOR + GRAMMAR)],
            reverse_sql=[f"DROP TRIGGER {name}", sql],
        )


class Migration(migrations.Migration):

    dependencies = [
        ("hosting", "0040_actions_m8_requirements"),
    ]

    operations = list(operations())
