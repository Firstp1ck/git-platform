from django.db import migrations


# SQLite CHECK constraints cannot compare rows in different tables. Both
# ends must already exist when an edge is added, even with deferred FKs.
def guard(table, event, condition):
    name = f"scope_{table}_{event.lower().replace(' ', '_')}"
    return migrations.RunSQL(
        [
            f"""CREATE TRIGGER {name} BEFORE {event} ON hosting_{table}
             WHEN {condition}
             BEGIN
                 SELECT RAISE(ABORT, 'Relationship must stay within one repository');
             END"""
        ],
        reverse_sql=f"DROP TRIGGER {name}",
    )


class Migration(migrations.Migration):
    dependencies = [("hosting", "0002_collaboration")]

    operations = [
        guard(table, event, condition)
        for table, condition in (
            (
                "issue",
                """NEW.parent_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM hosting_issue
                WHERE id = NEW.parent_id AND repo_id = NEW.repo_id
            )""",
            ),
            (
                "issueblock",
                """NOT EXISTS (
                SELECT 1 FROM hosting_issue a JOIN hosting_issue b ON a.repo_id = b.repo_id
                WHERE a.id = NEW.source_id AND b.id = NEW.target_id
            )""",
            ),
            (
                "issuepull",
                """NOT EXISTS (
                SELECT 1 FROM hosting_issue i JOIN hosting_pull p ON i.repo_id = p.repo_id
                WHERE i.id = NEW.issue_id AND p.id = NEW.pull_id
            )""",
            ),
        )
        for event in ("INSERT", "UPDATE")
    ] + [
        guard("issue", "UPDATE OF repo_id", "OLD.repo_id != NEW.repo_id"),
        guard("pull", "UPDATE OF repo_id", "OLD.repo_id != NEW.repo_id"),
    ]
