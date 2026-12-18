# M1 Actions definitions, pins, owner policies, runs, and admission attempts.

from importlib import import_module

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError

automation = import_module("hosting.migrations.0009_automation")
guard = automation.guard
changed = automation.changed
bad_hex = automation.bad_hex


def preserve_actions(apps, schema_editor):
    alias = schema_editor.connection.alias
    for model in (
        "ActionDefinition",
        "ActionPin",
        "ActionPolicy",
        "ActionRun",
        "ActionAttempt",
    ):
        if apps.get_model("hosting", model).objects.using(alias).exists():
            raise IrreversibleError(
                "Removing Actions tables would discard approved workflow policies or admission history. "
                "Restore the pre-upgrade backup."
            )
    if (
        apps.get_model("hosting", "Receipt")
        .objects.using(alias)
        .filter(endpoint__contains="/actions/")
        .exists()
    ):
        raise IrreversibleError(
            "Removing Actions tables would discard Actions API receipts. "
            "Restore the pre-upgrade backup."
        )


def guards():
    for table, key in {
        "actiondefinition": (
            "(repo_id=NEW.repo_id AND path=NEW.path AND source_commit=NEW.source_commit"
            " AND graph_sha256=NEW.graph_sha256)"
        ),
        "actionpin": (
            "(definition_id=NEW.definition_id AND call_path=NEW.call_path"
            " AND requested_ref=NEW.requested_ref)"
        ),
        "actionpolicy": "(repo_id=NEW.repo_id AND path=NEW.path AND version=NEW.version)",
        "actionrun": (
            "(repo_id=NEW.repo_id AND number=NEW.number)"
            " OR (repo_id=NEW.repo_id AND event_key=NEW.event_key AND path=NEW.path)"
        ),
        "actionattempt": (
            "(run_id=NEW.run_id AND attempt_number=NEW.attempt_number)"
            " OR (repo_id=NEW.repo_id AND admission_id=NEW.admission_id)"
        ),
    }.items():
        yield guard(
            f"actions_insert_{table}",
            f"INSERT ON hosting_{table}",
            f"EXISTS(SELECT 1 FROM hosting_{table} WHERE id=NEW.id OR {key})",
        )
        yield guard(f"actions_keep_{table}", f"DELETE ON hosting_{table}")

    yield guard("action_definition_immutable", "UPDATE ON hosting_actiondefinition")
    yield guard("action_pin_immutable", "UPDATE ON hosting_actionpin")
    yield guard("action_policy_immutable", "UPDATE ON hosting_actionpolicy")
    yield guard("action_run_immutable", "UPDATE ON hosting_actionrun")

    yield guard(
        "action_definition_valid",
        "INSERT ON hosting_actiondefinition",
        f"""
        NOT EXISTS(SELECT 1 FROM hosting_repository WHERE id=NEW.repo_id AND ready)
        OR instr(NEW.path, char(0)) OR instr(NEW.path, '..')
        OR (NEW.path NOT GLOB '.github/workflows/*.yml' AND NEW.path NOT GLOB '.github/workflows/*.yaml')
        OR {bad_hex('source_commit', 40)}
        OR {bad_hex('root_sha256', 64)}
        OR {bad_hex('graph_sha256', 64)}
        OR {bad_hex('approval_fingerprint', 64)}
        OR length(NEW.root_bytes) < 1 OR length(NEW.root_bytes) > 262144
        OR json_type(NEW.files) != 'array'
        OR json_type(NEW.triggers) != 'array'
        OR json_type(NEW.runner_pools) != 'array'
        OR json_type(NEW.max_permissions) != 'object'
        OR json_type(NEW.limits) != 'object'
        OR length(NEW.engine_revision) < 1
        """,
    )

    yield guard(
        "action_pin_valid",
        "INSERT ON hosting_actionpin",
        f"""
        NOT EXISTS(
            SELECT 1 FROM hosting_actiondefinition d
            WHERE d.id=NEW.definition_id AND d.repo_id=NEW.repo_id
        )
        OR length(NEW.call_path) < 1 OR instr(NEW.call_path, char(0))
        OR length(NEW.requested_ref) < 1 OR instr(NEW.requested_ref, char(0))
        OR length(NEW.resolved_ref) < 1 OR instr(NEW.resolved_ref, char(0))
        OR NEW.kind NOT IN ('local_action', 'local_workflow', 'remote_action')
        OR NEW.source_authority NOT IN ('repository', 'reviewed_pin')
        OR (NEW.content_sha256 != '' AND {bad_hex('content_sha256', 64)})
        """,
    )

    yield guard(
        "action_policy_append",
        "INSERT ON hosting_actionpolicy",
        f"""
        NOT EXISTS(
            SELECT 1 FROM hosting_repository r
            WHERE r.id=NEW.repo_id AND r.owner_id=NEW.author_id AND r.ready
        )
        OR NEW.version != 1 + coalesce(
            (SELECT max(version) FROM hosting_actionpolicy WHERE repo_id=NEW.repo_id AND path=NEW.path),
            0
        )
        OR NEW.enabled NOT IN (0, 1)
        OR {bad_hex('approval_fingerprint', 64)}
        OR NOT EXISTS(
            SELECT 1 FROM hosting_actiondefinition d
            WHERE d.id=NEW.definition_id AND d.repo_id=NEW.repo_id
              AND d.path=NEW.path AND d.approval_fingerprint=NEW.approval_fingerprint
        )
        OR (NOT NEW.enabled AND NOT EXISTS(
            SELECT 1 FROM hosting_actionpolicy p
            WHERE p.repo_id=NEW.repo_id AND p.path=NEW.path
              AND p.version=NEW.version - 1 AND p.enabled
              AND p.definition_id=NEW.definition_id
              AND p.approval_fingerprint=NEW.approval_fingerprint
        ))
        OR json_type(NEW.triggers) != 'array'
        OR json_type(NEW.runner_pools) != 'array'
        OR json_type(NEW.max_permissions) != 'object'
        """,
    )

    yield guard(
        "action_run_append",
        "INSERT ON hosting_actionrun",
        f"""
        NOT EXISTS(SELECT 1 FROM hosting_repository WHERE id=NEW.repo_id AND ready)
        OR NEW.number != 1 + coalesce(
            (SELECT max(number) FROM hosting_actionrun WHERE repo_id=NEW.repo_id),
            0
        )
        OR length(NEW.event_key) < 1 OR instr(NEW.event_key, char(0))
        OR length(NEW.event_name) < 1 OR instr(NEW.event_name, char(0))
        OR instr(NEW.path, char(0)) OR instr(NEW.path, '..')
        OR (NEW.path NOT GLOB '.github/workflows/*.yml' AND NEW.path NOT GLOB '.github/workflows/*.yaml')
        OR {bad_hex('source_commit', 40)}
        OR (NEW.definition_id IS NOT NULL AND NOT EXISTS(
            SELECT 1 FROM hosting_actiondefinition d
            WHERE d.id=NEW.definition_id AND d.repo_id=NEW.repo_id AND d.path=NEW.path
        ))
        OR (NEW.policy_id IS NOT NULL AND NOT EXISTS(
            SELECT 1 FROM hosting_actionpolicy p
            WHERE p.id=NEW.policy_id AND p.repo_id=NEW.repo_id AND p.path=NEW.path
        ))
        """,
    )

    yield guard(
        "action_attempt_append",
        "INSERT ON hosting_actionattempt",
        f"""
        NOT EXISTS(SELECT 1 FROM hosting_actionrun r WHERE r.id=NEW.run_id AND r.repo_id=NEW.repo_id)
        OR NEW.attempt_number != 1 + coalesce(
            (SELECT max(attempt_number) FROM hosting_actionattempt WHERE run_id=NEW.run_id),
            0
        )
        OR NEW.admission_id != 1 + coalesce(
            (SELECT max(admission_id) FROM hosting_actionattempt WHERE repo_id=NEW.repo_id),
            0
        )
        OR NEW.status NOT IN ('pending', 'rejected')
        OR NEW.trigger_kind NOT IN ('automatic', 'manual')
        OR length(NEW.reason) < 1
        OR length(NEW.engine_revision) < 1
        OR (NEW.graph_digest != '' AND {bad_hex('graph_digest', 64)})
        OR json_type(NEW.inputs) != 'object'
        OR json_type(NEW.diagnostics) != 'array'
        OR (NEW.policy_id IS NOT NULL AND NOT EXISTS(
            SELECT 1 FROM hosting_actionpolicy p
            JOIN hosting_actionrun r ON r.id=NEW.run_id
            WHERE p.id=NEW.policy_id
              AND p.repo_id=NEW.repo_id
              AND p.path=r.path
              AND p.version=NEW.policy_version
        ))
        OR (NEW.status = 'pending' AND (
            NEW.policy_id IS NULL OR NOT EXISTS(
                SELECT 1 FROM hosting_actionpolicy p
                JOIN hosting_actionrun r ON r.id=NEW.run_id
                WHERE p.id=NEW.policy_id
                  AND p.repo_id=NEW.repo_id
                  AND p.path=r.path
                  AND p.enabled
                  AND p.version=NEW.policy_version
                  AND p.version=(
                      SELECT max(p2.version) FROM hosting_actionpolicy p2
                      WHERE p2.repo_id=NEW.repo_id AND p2.path=r.path
                  )
            )
        ))
        OR NEW.visibility_version != (
            SELECT visibility_version FROM hosting_repository WHERE id=NEW.repo_id
        )
        OR NEW.mode_version != (
            SELECT version FROM hosting_repositorymode WHERE repo_id=NEW.repo_id
        )
        OR (NEW.trigger_kind = 'automatic' AND (
            NEW.actor_id != NEW.original_owner_id
            OR NEW.session_digest IS NOT NULL
            OR NEW.token_id IS NOT NULL
            OR NEW.token_digest IS NOT NULL
            OR NEW.token_scope IS NOT NULL
            OR NEW.token_repo_id IS NOT NULL
        ))
        OR (NEW.trigger_kind = 'manual' AND NOT (
            (NEW.session_digest IS NOT NULL AND NOT {bad_hex('session_digest', 64)}
             AND NEW.token_id IS NULL AND NEW.token_digest IS NULL
             AND NEW.token_scope IS NULL AND NEW.token_repo_id IS NULL)
            OR
            (NEW.session_digest IS NULL AND NEW.token_id IS NOT NULL
             AND NEW.token_digest IS NOT NULL AND NOT {bad_hex('token_digest', 64)}
             AND NEW.token_scope IS NOT NULL)
        ))
        """,
    )

    yield guard(
        "action_attempt_transition",
        "UPDATE ON hosting_actionattempt",
        changed(
            "id run_id repo_id attempt_number admission_id actor_id original_owner_id"
            " trigger_kind session_digest token_id token_digest token_scope token_repo_id"
            " policy_id policy_version visibility_version mode_version engine_revision"
            " inputs graph_digest diagnostics created_at"
        )
        + " OR OLD.status != 'pending' OR NEW.status != 'invalidated' OR length(NEW.reason) < 1",
    )

    yield migrations.RunSQL(
        """
        CREATE TRIGGER actions_invalidate_visibility
        AFTER UPDATE OF visibility_version ON hosting_repository
        WHEN NEW.visibility_version != OLD.visibility_version
        BEGIN
            UPDATE hosting_actionattempt
               SET status='invalidated', reason='visibility_changed'
             WHERE repo_id=NEW.id AND status='pending';
        END
        """,
        reverse_sql="DROP TRIGGER actions_invalidate_visibility",
    )

    yield migrations.RunSQL(
        """
        CREATE TRIGGER actions_invalidate_mode
        AFTER UPDATE OF mode, version ON hosting_repositorymode
        WHEN NEW.mode != OLD.mode OR NEW.version != OLD.version
        BEGIN
            UPDATE hosting_actionattempt
               SET status='invalidated',
                   reason=CASE
                       WHEN NEW.mode != OLD.mode AND (OLD.mode='private' OR NEW.mode='private')
                       THEN 'visibility_changed'
                       ELSE 'mode_changed'
                   END
             WHERE repo_id=NEW.repo_id AND status='pending';
        END
        """,
        reverse_sql="DROP TRIGGER actions_invalidate_mode",
    )


class Migration(migrations.Migration):
    dependencies = [
        ("hosting", "0017_run_artifacts"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ActionDefinition",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("path", models.CharField(max_length=255)),
                ("source_commit", models.CharField(max_length=40)),
                ("root_bytes", models.BinaryField()),
                ("root_sha256", models.CharField(max_length=64)),
                ("graph_sha256", models.CharField(max_length=64)),
                ("approval_fingerprint", models.CharField(db_index=True, max_length=64)),
                ("files", models.JSONField()),
                ("triggers", models.JSONField()),
                ("runner_pools", models.JSONField()),
                ("max_permissions", models.JSONField()),
                ("limits", models.JSONField()),
                ("engine_revision", models.CharField(max_length=64)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "repo",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="hosting.repository"
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["repo", "path", "approval_fingerprint"],
                        name="hosting_act_repo_id_3213c0_idx",
                    )
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("repo", "path", "source_commit", "graph_sha256"),
                        name="action_definition_unique",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="ActionPin",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("call_path", models.CharField(max_length=255)),
                ("kind", models.CharField(max_length=20)),
                ("requested_ref", models.CharField(max_length=255)),
                ("resolved_ref", models.CharField(max_length=255)),
                ("content_sha256", models.CharField(default="", max_length=64)),
                ("source_authority", models.CharField(max_length=20)),
                (
                    "definition",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="pins",
                        to="hosting.actiondefinition",
                    ),
                ),
                (
                    "repo",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="hosting.repository"
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("definition", "call_path", "requested_ref"),
                        name="action_pin_unique",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("kind__in", ("local_action", "local_workflow", "remote_action")),
                            ("source_authority__in", ("repository", "reviewed_pin")),
                        ),
                        name="valid_action_pin",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="ActionPolicy",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("path", models.CharField(max_length=255)),
                ("version", models.PositiveBigIntegerField()),
                ("enabled", models.BooleanField(default=True)),
                ("approval_fingerprint", models.CharField(max_length=64)),
                ("triggers", models.JSONField()),
                ("runner_pools", models.JSONField()),
                ("max_permissions", models.JSONField()),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "author",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
                    ),
                ),
                (
                    "definition",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="hosting.actiondefinition",
                    ),
                ),
                (
                    "repo",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="hosting.repository"
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["repo", "path", "id"], name="hosting_act_repo_id_e83666_idx"
                    )
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("repo", "path", "version"), name="action_policy_version"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("version__gt", 0)),
                        name="action_policy_positive_version",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="ActionRun",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("number", models.PositiveBigIntegerField()),
                ("event_key", models.CharField(max_length=128)),
                ("event_name", models.CharField(max_length=64)),
                ("path", models.CharField(max_length=255)),
                ("source_commit", models.CharField(max_length=40)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "definition",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="hosting.actiondefinition",
                    ),
                ),
                (
                    "policy",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="hosting.actionpolicy",
                    ),
                ),
                (
                    "repo",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="hosting.repository"
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=("repo", "number"), name="action_run_number"),
                    models.UniqueConstraint(
                        fields=("repo", "event_key", "path"), name="action_run_event_workflow"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("number__gt", 0)), name="action_run_positive_number"
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="ActionAttempt",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("attempt_number", models.PositiveBigIntegerField()),
                ("admission_id", models.PositiveBigIntegerField()),
                ("trigger_kind", models.CharField(max_length=16)),
                ("session_digest", models.CharField(max_length=64, null=True)),
                ("token_id", models.PositiveBigIntegerField(null=True)),
                ("token_digest", models.CharField(max_length=64, null=True)),
                ("token_scope", models.CharField(max_length=7, null=True)),
                ("token_repo_id", models.PositiveBigIntegerField(null=True)),
                ("policy_version", models.PositiveBigIntegerField(null=True)),
                ("visibility_version", models.PositiveBigIntegerField(default=0)),
                ("mode_version", models.PositiveBigIntegerField(default=1)),
                ("engine_revision", models.CharField(max_length=64)),
                ("inputs", models.JSONField()),
                ("graph_digest", models.CharField(default="", max_length=64)),
                ("status", models.CharField(max_length=16)),
                ("reason", models.CharField(max_length=64)),
                ("diagnostics", models.JSONField()),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "actor",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="action_attempts",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "original_owner",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="owned_action_attempts",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "policy",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="hosting.actionpolicy",
                    ),
                ),
                (
                    "repo",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="hosting.repository"
                    ),
                ),
                (
                    "run",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="attempts",
                        to="hosting.actionrun",
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["repo", "status", "admission_id"],
                        name="hosting_act_repo_id_4c749f_idx",
                    )
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("run", "attempt_number"), name="action_attempt_number"
                    ),
                    models.UniqueConstraint(
                        fields=("repo", "admission_id"), name="action_attempt_admission"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("attempt_number__gt", 0),
                            ("admission_id__gt", 0),
                            ("status__in", ("pending", "rejected", "invalidated")),
                            ("trigger_kind__in", ("automatic", "manual")),
                        ),
                        name="valid_action_attempt",
                    ),
                ],
            },
        ),
        *guards(),
        migrations.RunPython(migrations.RunPython.noop, preserve_actions),
    ]
