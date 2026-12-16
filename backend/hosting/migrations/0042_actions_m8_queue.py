from importlib import import_module

import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError

automation = import_module("hosting.migrations.0009_automation")
m3 = import_module("hosting.migrations.0020_actions_m3")
guard = automation.guard
changed = automation.changed
bad_hex = automation.bad_hex

EVENT_NAMES = (
    "push",
    "create",
    "delete",
    "pull_request",
    "pull_request_review",
    "pull_request_target",
    "issues",
    "issue_comment",
    "release",
    "discussion",
    "discussion_comment",
    "schedule",
    "repository_dispatch",
    "workflow_run",
    "workflow_dispatch",
    "merge_group",
    "discovery_gap",
)
# Only the event table's own triggers: a remake drops those and leaves other tables' alone.
OWN = [(name, sql) for name, sql in m3.TRIGGERS if " ON hosting_actionevent\n" in sql]
assert [name for name, _sql in OWN] == ["actions_keep_actionevent", "action_event_immutable"]
EVENT_TRIGGERS = [sql for _name, sql in OWN]
DROP_EVENT_TRIGGERS = [f"DROP TRIGGER {name}" for name, _sql in OWN]

# The queue-checked rule this attempt merges into, found through the attempt's pull request.
QUEUE_RULE = """
    SELECT 1 FROM hosting_mergepolicy m JOIN hosting_actionrequirements r ON r.policy_id=m.id
    JOIN hosting_pull p ON p.repo_id=m.repo_id
    WHERE p.id=NEW.pull_id AND 'refs/heads/'||m.branch=NEW.target_ref AND r.queue"""


def refuse_downgrade(apps, schema_editor):
    db = schema_editor.connection.alias
    if (
        apps.get_model("hosting", "MergeCandidate").objects.using(db).exists()
        or apps.get_model("hosting", "ActionEvent").objects.using(db).filter(event_name="merge_group").exists()
        or apps.get_model("hosting", "ActionRequirements").objects.using(db).filter(queue=True).exists()
    ):
        raise IrreversibleError(
            "Cannot reverse 0042_actions_m8_queue while queue candidates, merge_group events or queue "
            "checks exist; restore the pre-upgrade backup."
        )


def noop(apps, schema_editor):
    pass


def guards():
    yield guard(
        "actions_requirements_queue_insert",
        "INSERT ON hosting_actionrequirements",
        "NEW.queue NOT IN (0,1) OR (NEW.queue AND NOT EXISTS("
        "SELECT 1 FROM hosting_mergepolicy WHERE id=NEW.policy_id AND queue_only))",
    )
    yield guard(
        "actions_requirements_queue_update",
        "UPDATE ON hosting_actionrequirements",
        "NEW.queue NOT IN (0,1) OR (NEW.queue AND NOT EXISTS("
        "SELECT 1 FROM hosting_mergepolicy WHERE id=NEW.policy_id AND queue_only))",
    )
    yield guard(
        "actions_queue_policy",
        "UPDATE ON hosting_mergepolicy",
        "NOT NEW.queue_only AND EXISTS(SELECT 1 FROM hosting_actionrequirements WHERE policy_id=OLD.id AND queue)",
    )
    # A candidate starts under test for a waiting queued attempt of a queue-checked rule, with the
    # attempt's inputs, the rule's current version and the merge_group event that names it.
    yield guard(
        "merge_candidate_insert",
        "INSERT ON hosting_mergecandidate",
        f"""
        NEW.status!='testing' OR {bad_hex("tree_oid", 40)}
        OR EXISTS(SELECT 1 FROM hosting_mergecandidate WHERE attempt_id=NEW.attempt_id OR event_id=NEW.event_id)
        OR NOT EXISTS(SELECT 1 FROM hosting_mergeattempt a JOIN hosting_pull p ON p.id=a.pull_id
            JOIN hosting_mergepolicy m ON m.repo_id=p.repo_id AND 'refs/heads/'||m.branch=a.target_ref
            JOIN hosting_actionrequirements r ON r.policy_id=m.id
            WHERE a.id=NEW.attempt_id AND a.status='waiting' AND a.queued AND r.queue
            AND p.repo_id=NEW.repo_id AND a.base_oid=NEW.base_oid AND a.head_oid=NEW.head_oid
            AND m.version=NEW.rule_version
            AND NEW.logical_ref='refs/heads/gh-readonly-queue/'||p.base||'/pr-'||p.number||'-'||a.head_oid)
        OR NOT EXISTS(SELECT 1 FROM hosting_actionevent e WHERE e.id=NEW.event_id AND e.repo_id=NEW.repo_id
            AND e.event_name='merge_group' AND e.origin_op='queue:'||NEW.attempt_id
            AND e.ref=NEW.logical_ref AND e.peeled_commit=NEW.candidate_oid)
        """,
    )
    yield guard(
        "merge_candidate_update",
        "UPDATE ON hosting_mergecandidate",
        changed("attempt_id repo_id base_oid head_oid tree_oid candidate_oid logical_ref rule_version event_id created_at")
        # The status CHECK leaves used and invalidated as the only targets of a change from testing.
        + " OR (NEW.status IS NOT OLD.status AND OLD.status!='testing')",
    )
    yield guard("merge_candidate_keep", "DELETE ON hosting_mergecandidate")
    # A queued attempt of a queue-checked rule publishes only its own candidate, marked used in the
    # same transaction, with the same commit and tree.
    yield guard(
        "merge_candidate_publish",
        "UPDATE OF status ON hosting_mergeattempt",
        f"""
        OLD.status='waiting' AND NEW.status='publishing' AND (
            EXISTS(SELECT 1 FROM hosting_mergecandidate c WHERE c.attempt_id=NEW.id
                AND (c.status!='used' OR c.candidate_oid IS NOT NEW.candidate_oid OR c.tree_oid IS NOT NEW.tree_oid))
            OR (NEW.queued AND EXISTS({QUEUE_RULE})
                AND NOT EXISTS(SELECT 1 FROM hosting_mergecandidate WHERE attempt_id=NEW.id)))
        """,
    )
    yield migrations.RunSQL(
        [
            """CREATE TRIGGER merge_candidate_invalidate AFTER UPDATE OF status ON hosting_mergeattempt
            WHEN NEW.status NOT IN ('waiting','publishing')
            BEGIN UPDATE hosting_mergecandidate SET status='invalidated'
                WHERE attempt_id=NEW.id AND status='testing'; END"""
        ],
        reverse_sql="DROP TRIGGER merge_candidate_invalidate",
    )


class Migration(migrations.Migration):

    dependencies = [
        ("hosting", "0041_actions_m8_requirements_grammar"),
    ]

    operations = [
        # Remaking the event table drops its own triggers, in both directions.
        migrations.RunSQL(migrations.RunSQL.noop, reverse_sql=EVENT_TRIGGERS),
        migrations.RemoveConstraint(model_name="actionevent", name="valid_action_event"),
        migrations.AddConstraint(
            model_name="actionevent",
            constraint=models.CheckConstraint(
                condition=models.Q(("event_name__in", EVENT_NAMES))
                & models.Q(("status__in", ("pending", "processed", "gap", "suppressed"))),
                name="valid_action_event",
            ),
        ),
        migrations.RunSQL(EVENT_TRIGGERS, reverse_sql=DROP_EVENT_TRIGGERS),
        # A plain AddField would remake hosting_actionrequirements and drop its 0041 guards.
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddField(
                    model_name="actionrequirements",
                    name="queue",
                    field=models.BooleanField(default=False),
                ),
            ],
            database_operations=[
                migrations.RunSQL(
                    'ALTER TABLE hosting_actionrequirements ADD COLUMN "queue" bool NOT NULL DEFAULT 0',
                    reverse_sql='ALTER TABLE hosting_actionrequirements DROP COLUMN "queue"',
                ),
            ],
        ),
        migrations.CreateModel(
            name="MergeCandidate",
            fields=[
                (
                    "attempt",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        primary_key=True,
                        related_name="candidate",
                        serialize=False,
                        to="hosting.mergeattempt",
                    ),
                ),
                ("base_oid", models.CharField(max_length=40)),
                ("head_oid", models.CharField(max_length=40)),
                ("tree_oid", models.CharField(max_length=40)),
                ("candidate_oid", models.CharField(max_length=40)),
                ("logical_ref", models.CharField(max_length=255)),
                ("rule_version", models.PositiveBigIntegerField()),
                ("status", models.CharField(default="testing", max_length=12)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "event",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT, related_name="+", to="hosting.actionevent"
                    ),
                ),
                (
                    "repo",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, related_name="+", to="hosting.repository"
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("status__in", ("testing", "used", "invalidated"))),
                        name="merge_candidate_status",
                    )
                ],
            },
        ),
        *guards(),
        migrations.RunPython(noop, refuse_downgrade),
    ]
