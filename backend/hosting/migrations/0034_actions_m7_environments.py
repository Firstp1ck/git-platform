from importlib import import_module

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError

automation = import_module("hosting.migrations.0009_automation")
guard = automation.guard
changed = automation.changed
bad_hex = automation.bad_hex

CLOCK = "(SELECT revision FROM hosting_actionsettingsclock WHERE repo_id=NEW.repo_id)"
# Names fit one URL segment and are not only dots; the key is the case-folded name.
BAD_NAME = """(typeof(NEW.name) != 'text' OR instr(NEW.name, char(0)) OR length(NEW.name) NOT BETWEEN 1 AND 255
    OR NEW.name GLOB '*[^A-Za-z0-9._-]*' OR trim(NEW.name, '.') = '' OR NEW.key IS NOT lower(NEW.name))"""
BAD_RULES = """(NOT json_valid(NEW.reviewers) OR json_type(NEW.reviewers) != 'array'
    OR json_array_length(NEW.reviewers) > 6 OR NOT json_valid(NEW.patterns)
    OR json_type(NEW.patterns) != 'array' OR json_array_length(NEW.patterns) > 50
    OR NEW.wait_minutes NOT BETWEEN 0 AND 43200 OR NEW.branch_policy NOT IN ('all', 'protected', 'selected')
    OR (NEW.branch_policy = 'selected') != (json_array_length(NEW.patterns) > 0))"""
DECISION = changed("decided_by_id decided_at comment")
# Nobody decides a run they started: neither the attempt's actor nor its event actor.
STARTER = """NEW.decided_by_id IN (
    SELECT a.actor_id FROM hosting_actionattempt a JOIN hosting_actionjob j ON j.attempt_id=a.id WHERE j.id=NEW.job_id
    UNION SELECT a.event_actor_id FROM hosting_actionattempt a JOIN hosting_actionjob j ON j.attempt_id=a.id
    WHERE j.id=NEW.job_id AND a.event_actor_id IS NOT NULL)"""


def refuse_downgrade(apps, schema_editor):
    alias = schema_editor.connection.alias
    if (
        apps.get_model("hosting", "ActionEnvironment").objects.using(alias).exists()
        or apps.get_model("hosting", "ActionEnvironmentGate").objects.using(alias).exists()
    ):
        raise IrreversibleError(
            "Cannot reverse 0034_actions_m7_environments while Actions environments or their "
            "gates exist; restore the pre-upgrade backup."
        )


class Migration(migrations.Migration):

    dependencies = [
        ("hosting", "0033_actions_variable_delete_clock"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ActionEnvironment",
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
                ("name", models.CharField(max_length=255)),
                ("key", models.CharField(max_length=255)),
                ("version", models.PositiveBigIntegerField()),
                ("reviewers", models.JSONField()),
                ("wait_minutes", models.PositiveIntegerField()),
                ("branch_policy", models.CharField(max_length=16)),
                ("patterns", models.JSONField()),
                ("created_at", models.DateTimeField()),
                ("updated_at", models.DateTimeField()),
                (
                    "repo",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="hosting.repository",
                    ),
                ),
                (
                    "updated_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("repo", "key"), name="action_environment_key"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("version__gte", 1),
                            ("wait_minutes__lte", 43200),
                            ("branch_policy__in", ("all", "protected", "selected")),
                        ),
                        name="valid_action_environment",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="ActionEnvironmentGate",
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
                ("environment_pk", models.PositiveBigIntegerField()),
                ("environment_name", models.CharField(max_length=255)),
                ("revision", models.PositiveBigIntegerField()),
                ("needs_review", models.BooleanField()),
                ("release_at", models.DateTimeField()),
                ("expires_at", models.DateTimeField()),
                ("digest", models.CharField(max_length=64)),
                ("status", models.CharField(max_length=16)),
                ("decided_at", models.DateTimeField(null=True)),
                ("comment", models.TextField(default="")),
                ("created_at", models.DateTimeField()),
                (
                    "decided_by",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "job",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="environment_gate",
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
                        fields=["status", "expires_at"],
                        name="hosting_act_status_d99ec2_idx",
                    )
                ],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(
                            (
                                "status__in",
                                (
                                    "pending",
                                    "approved",
                                    "rejected",
                                    "expired",
                                    "invalidated",
                                ),
                            )
                        ),
                        name="valid_action_environment_gate",
                    )
                ],
            },
        ),
        guard(
            "action_environment_insert",
            "INSERT ON hosting_actionenvironment",
            f"""
            EXISTS(SELECT 1 FROM hosting_actionenvironment
                WHERE id=NEW.id OR (repo_id=NEW.repo_id AND key=NEW.key))
            OR (SELECT count(*) FROM hosting_actionenvironment WHERE repo_id=NEW.repo_id) >= 100
            OR NEW.version IS NOT {CLOCK} OR NEW.updated_at != NEW.created_at
            OR {BAD_NAME} OR {BAD_RULES}
            """,
        ),
        guard(
            "action_environment_update",
            "UPDATE ON hosting_actionenvironment",
            changed("id repo_id name key created_at")
            + f"""
            OR NEW.version IS NOT {CLOCK} OR NEW.version <= OLD.version
            OR NEW.updated_at < OLD.updated_at OR {BAD_RULES}
            """,
        ),
        # A gate opens only for a waiting job of its own repository, undecided.
        guard(
            "action_environment_gate_insert",
            "INSERT ON hosting_actionenvironmentgate",
            f"""
            EXISTS(SELECT 1 FROM hosting_actionenvironmentgate WHERE id=NEW.id OR job_id=NEW.job_id)
            OR NOT EXISTS(SELECT 1 FROM hosting_actionjob
                WHERE id=NEW.job_id AND repo_id=NEW.repo_id AND status='waiting')
            OR NEW.status NOT IN ('pending', 'approved') OR (NEW.status = 'pending') != NEW.needs_review
            OR NEW.decided_by_id IS NOT NULL OR NEW.decided_at IS NOT NULL OR NEW.comment != ''
            OR NEW.revision < 1 OR NEW.release_at < NEW.created_at OR NEW.expires_at <= NEW.created_at
            OR length(NEW.environment_name) NOT BETWEEN 1 AND 255 OR {bad_hex("digest")}
            """,
        ),
        # Binding facts never change. A pending gate is decided once by someone who did not start
        # the run, or expires or is invalidated; an approved gate may only be invalidated.
        guard(
            "action_environment_gate_update",
            "UPDATE ON hosting_actionenvironmentgate",
            changed(
                "id job_id repo_id environment_pk environment_name revision needs_review release_at "
                "expires_at digest created_at"
            )
            + f"""
            OR NOT (
                (NEW.status = OLD.status AND NOT ({DECISION}))
                OR (OLD.status = 'pending' AND NEW.status IN ('approved', 'rejected')
                    AND OLD.decided_by_id IS NULL AND NEW.decided_by_id IS NOT NULL
                    AND NEW.decided_at IS NOT NULL AND length(NEW.comment) <= 1000 AND NOT {STARTER})
                OR (OLD.status = 'pending' AND NEW.status IN ('expired', 'invalidated') AND NOT ({DECISION}))
                OR (OLD.status = 'approved' AND NEW.status = 'invalidated' AND NOT ({DECISION}))
            )
            """,
        ),
        guard("action_environment_gate_keep", "DELETE ON hosting_actionenvironmentgate"),
        # A delete consumes a revision so a later row can never take the deleted row's version.
        migrations.RunSQL(
            [
                """CREATE TRIGGER action_environment_delete_clock AFTER DELETE ON hosting_actionenvironment
                BEGIN
                    UPDATE hosting_actionsettingsclock SET revision = revision + 1 WHERE repo_id = OLD.repo_id;
                END"""
            ],
            reverse_sql="DROP TRIGGER action_environment_delete_clock",
        ),
        migrations.RunPython(migrations.RunPython.noop, refuse_downgrade),
    ]
