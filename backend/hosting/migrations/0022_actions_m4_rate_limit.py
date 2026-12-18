from django.db import migrations, models

GRANT_KEEP = """
CREATE TRIGGER actions_keep_actiongrant
BEFORE DELETE ON hosting_actiongrant
BEGIN
    SELECT RAISE(ABORT, 'actions_keep_actiongrant');
END
"""

GRANT_IMMUTABLE_COLUMNS = """
WHEN NEW.repo_id != OLD.repo_id
  OR NEW.job_id != OLD.job_id
  OR NEW.claim_id != OLD.claim_id
  OR NEW.kind != OLD.kind
  OR NEW.token_digest != OLD.token_digest
  OR NEW.scopes != OLD.scopes
  OR NEW.audience != OLD.audience
  OR NEW.authority_version != OLD.authority_version
  OR NEW.generation != OLD.generation
  OR NEW.expires_at != OLD.expires_at
  OR (OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS NULL)
"""

GRANT_IMMUTABLE_0021 = f"""
CREATE TRIGGER action_grant_immutable
BEFORE UPDATE ON hosting_actiongrant
{GRANT_IMMUTABLE_COLUMNS}
BEGIN
    SELECT RAISE(ABORT, 'action_grant_immutable');
END
"""

# The request counter only grows, so a grant's rate budget cannot be reset by an update.
GRANT_IMMUTABLE_0022 = f"""
CREATE TRIGGER action_grant_immutable
BEFORE UPDATE ON hosting_actiongrant
{GRANT_IMMUTABLE_COLUMNS}
  OR NEW.request_count < OLD.request_count
BEGIN
    SELECT RAISE(ABORT, 'action_grant_immutable');
END
"""

DROP = [
    "DROP TRIGGER IF EXISTS actions_keep_actiongrant",
    "DROP TRIGGER IF EXISTS action_grant_immutable",
]


class Migration(migrations.Migration):
    """Count compatibility requests per grant; SQLite rebuilds the table, so triggers are recreated."""

    dependencies = [
        ("hosting", "0021_actions_m4"),
    ]

    operations = [
        migrations.RunSQL(sql=DROP, reverse_sql=[GRANT_KEEP, GRANT_IMMUTABLE_0021]),
        migrations.AddField(
            model_name="actiongrant",
            name="request_count",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.RunSQL(sql=[GRANT_KEEP, GRANT_IMMUTABLE_0022], reverse_sql=DROP),
    ]
