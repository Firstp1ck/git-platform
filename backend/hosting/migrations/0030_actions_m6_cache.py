
from importlib import import_module

import django.db.models.deletion
from django.db import migrations, models

automation = import_module("hosting.migrations.0009_automation")
guard = automation.guard
bad_hex = automation.bad_hex
changed = automation.changed

# A scope is a branch, a tag or a pull request's merge ref.
BAD_SCOPE = """NOT (NEW.scope GLOB 'refs/heads/?*' OR NEW.scope GLOB 'refs/tags/?*'
    OR NEW.scope GLOB 'refs/pull/[1-9]*/merge') OR instr(NEW.scope, char(0))"""
BAD_KEY = "NEW.key = '' OR length(NEW.key) > 512 OR instr(NEW.key, ',') OR instr(NEW.key, char(0))"
RUNNING_JOB = """EXISTS(SELECT 1 FROM hosting_actionjob j
    WHERE j.id=NEW.job_id AND j.repo_id=NEW.repo_id AND j.status='running')"""
SEALED = "NEW.size IS NULL OR NEW.size < 1 OR NEW.finalized_at IS NULL OR NEW.used_at IS NULL OR " + bad_hex("sha256")


class Migration(migrations.Migration):

    dependencies = [
        ("hosting", "0029_actions_m6_artifact_rpc"),
    ]

    operations = [
        migrations.CreateModel(
            name="CacheEntry",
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
                ("scope", models.CharField(max_length=255)),
                ("key", models.CharField(max_length=512)),
                ("version", models.CharField(max_length=64)),
                ("token", models.CharField(max_length=32, unique=True)),
                (
                    "state",
                    models.CharField(
                        choices=[
                            ("open", "open"),
                            ("finalized", "finalized"),
                            ("abandoned", "abandoned"),
                            ("evicted", "evicted"),
                        ],
                        default="open",
                        max_length=16,
                    ),
                ),
                ("size", models.PositiveIntegerField(null=True)),
                ("sha256", models.CharField(default="", max_length=64)),
                ("created_at", models.DateTimeField()),
                ("expires_at", models.DateTimeField()),
                ("finalized_at", models.DateTimeField(null=True)),
                ("used_at", models.DateTimeField(null=True)),
                ("closed_at", models.DateTimeField(null=True)),
                (
                    "job",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="hosting.actionjob",
                    ),
                ),
                (
                    "repo",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="hosting.repository",
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["repo", "scope", "version", "state"],
                        name="hosting_cac_repo_id_626db8_idx",
                    ),
                    models.Index(
                        fields=["state", "used_at"], name="hosting_cac_state_33be83_idx"
                    ),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("state__in", ("open", "finalized"))),
                        fields=("repo", "scope", "key", "version"),
                        name="cache_entry_live",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("state__in", ("open", "finalized", "abandoned", "evicted"))
                        ),
                        name="cache_entry_state",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(
                                ("closed_at__isnull", True),
                                ("state__in", ("open", "finalized")),
                            ),
                            models.Q(
                                ("closed_at__isnull", False),
                                ("state__in", ("abandoned", "evicted")),
                            ),
                            _connector="OR",
                        ),
                        name="cache_entry_closed",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("state__in", ("open", "abandoned")),
                            models.Q(
                                ("finalized_at__isnull", False),
                                ("size__isnull", False),
                                ("used_at__isnull", False),
                            ),
                            _connector="OR",
                        ),
                        name="cache_entry_sealed",
                    ),
                ],
            },
        ),
        # REPLACE could delete a conflicting entry without firing the delete guard.
        guard(
            "cache_entry_insert",
            "INSERT ON hosting_cacheentry",
            f"""
            EXISTS(SELECT 1 FROM hosting_cacheentry WHERE id=NEW.id OR token=NEW.token
                OR (repo_id=NEW.repo_id AND scope=NEW.scope AND key=NEW.key AND version=NEW.version
                    AND state IN ('open','finalized')))
            OR NEW.state != 'open' OR NEW.closed_at IS NOT NULL OR NEW.finalized_at IS NOT NULL
            OR NEW.used_at IS NOT NULL OR NEW.size IS NOT NULL OR NEW.sha256 != ''
            OR {bad_hex('token', 32)} OR {bad_hex('version')} OR NEW.expires_at <= NEW.created_at
            OR {BAD_SCOPE} OR {BAD_KEY} OR NOT {RUNNING_JOB}
            """,
        ),
        # Open entries finalize while their job runs, or close. A finalized entry changes only its
        # last use, never to NULL (a NULL comparison would not raise), until it is evicted. Closed
        # entries are terminal.
        guard(
            "cache_entry_transition",
            "UPDATE ON hosting_cacheentry",
            changed("id repo_id job_id scope key version token created_at expires_at")
            + f"""
            OR OLD.state IN ('abandoned','evicted')
            OR (OLD.state='open' AND NOT (
                (NEW.state='finalized' AND NOT ({SEALED}) AND {RUNNING_JOB})
                OR (NEW.state='abandoned' AND NOT ({changed("size sha256 finalized_at used_at")}))
            ))
            OR (OLD.state='finalized' AND (
                {changed("size sha256 finalized_at")}
                OR NOT ((NEW.state='finalized' AND NEW.used_at IS NOT NULL AND NEW.used_at >= OLD.used_at)
                    OR (NEW.state='evicted' AND NEW.used_at IS OLD.used_at))
            ))
            """,
        ),
        guard("cache_entry_keep", "DELETE ON hosting_cacheentry", "OLD.state IN ('open','finalized')"),
    ]
