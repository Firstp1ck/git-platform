from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("hosting", "0003_issue_repository_scope")]

    # SQLite REPLACE can retain the target ID while changing repository
    # without firing the repository UPDATE guards.
    operations = [
        migrations.RunSQL(
            [
                f"""CREATE TRIGGER keep_{table}_repository BEFORE INSERT ON hosting_{table}
                    WHEN EXISTS (SELECT 1 FROM hosting_{table}
                                 WHERE id = NEW.id AND repo_id != NEW.repo_id)
                    BEGIN
                        SELECT RAISE(ABORT, 'Cannot transfer a relationship target');
                    END""",
                f"""CREATE TRIGGER keep_{table}_id BEFORE UPDATE ON hosting_{table}
                    WHEN OLD.id != NEW.id
                    BEGIN
                        SELECT RAISE(ABORT, 'Cannot change a relationship target ID');
                    END""",
            ],
            reverse_sql=[
                f"DROP TRIGGER keep_{table}_repository",
                f"DROP TRIGGER keep_{table}_id",
            ],
        )
        for table in ("issue", "pull")
    ]
