from importlib import import_module

from django.db import migrations, models

guard = import_module("hosting.migrations.0009_automation").guard

# The store's RFC 6838 pattern: one lower-case type/subtype pair, each part 1 to 63 characters
# starting with a letter or digit. length() and GLOB stop at a NUL, so instr() checks it first.
BAD_TYPE = """(typeof(NEW.content_type) != 'text' OR instr(NEW.content_type, char(0))
    OR length(NEW.content_type) > 127
    OR NEW.content_type NOT GLOB '[a-z0-9]*/[a-z0-9]*' OR NEW.content_type GLOB '*/*/*'
    OR NEW.content_type GLOB '*[^a-z0-9!#$&^_.+/-]*'
    OR instr(NEW.content_type, '/') > 64 OR length(NEW.content_type) - instr(NEW.content_type, '/') > 63)"""


def refuse_downgrade(apps, schema_editor):
    if apps.get_model("hosting", "ArtifactReservation").objects.exclude(content_type="application/zip").exists():
        raise RuntimeError("raw (non-zip) artifact reservations exist; an older schema would serve them as zip files")


class Migration(migrations.Migration):

    dependencies = [
        ("hosting", "0046_actions_secret_key_id_nul"),
    ]

    operations = [
        # A plain AddField would remake hosting_artifactreservation and drop its guard triggers.
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddField(
                    model_name="artifactreservation",
                    name="content_type",
                    field=models.CharField(default="application/zip", max_length=127),
                ),
            ],
            database_operations=[
                migrations.RunSQL(
                    """ALTER TABLE "hosting_artifactreservation"
                       ADD COLUMN "content_type" varchar(127) NOT NULL DEFAULT 'application/zip'""",
                    reverse_sql='ALTER TABLE "hosting_artifactreservation" DROP COLUMN "content_type"',
                ),
            ],
        ),
        guard("reservation_content_type", "INSERT ON hosting_artifactreservation", BAD_TYPE),
        guard(
            "reservation_content_type_keep",
            "UPDATE OF content_type ON hosting_artifactreservation",
            "NEW.content_type IS NOT OLD.content_type",
        ),
        migrations.RunPython(migrations.RunPython.noop, refuse_downgrade),
    ]
