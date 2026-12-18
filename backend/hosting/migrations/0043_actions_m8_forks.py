from importlib import import_module

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError

guard = import_module("hosting.migrations.0009_automation").guard

# The pull request's newest published revision, the only one a member can approve.
CURRENT = """
    SELECT 1 FROM hosting_proposalrevision r JOIN hosting_pull p ON p.id=r.pull_id
    WHERE r.id=NEW.revision_id AND r.pull_id=NEW.pull_id AND r.repo_id=NEW.repo_id AND p.repo_id=NEW.repo_id
    AND r.pack IS NULL AND p.author_id!=NEW.approver_id
    AND r.generation=(SELECT MAX(generation) FROM hosting_proposalrevision WHERE pull_id=NEW.pull_id)"""

# One pull_request event per approval, naming the approved revision's pull request and pair. Its
# generation is the pull request's current one, which reopening raises without a new revision.
APPROVED_EVENT = """
    SELECT 1 FROM hosting_actionforkapproval a JOIN hosting_proposalrevision r ON r.id=a.revision_id
    JOIN hosting_pull p ON p.id=a.pull_id JOIN hosting_pulllifecycle l ON l.pull_id=p.id
    WHERE NEW.origin_op='fork_approval:'||a.id AND a.repo_id=NEW.repo_id AND NEW.event_name='pull_request'
    AND NEW.pull_number=p.number AND NEW.pull_generation=l.generation
    AND NEW.base_oid=r.base_oid AND NEW.head_oid=r.head_oid"""


def guards():
    yield guard(
        "fork_approval_insert",
        "INSERT ON hosting_actionforkapproval",
        f"EXISTS(SELECT 1 FROM hosting_actionforkapproval WHERE id=NEW.id) OR NOT EXISTS({CURRENT})",
    )
    yield guard("fork_approval_immutable", "UPDATE ON hosting_actionforkapproval")
    yield guard("fork_approval_keep", "DELETE ON hosting_actionforkapproval")
    yield guard(
        "action_event_fork_approval",
        "INSERT ON hosting_actionevent",
        f"""NEW.origin_op GLOB 'fork_approval:*' AND (NOT EXISTS({APPROVED_EVENT})
        OR EXISTS(SELECT 1 FROM hosting_actionevent WHERE repo_id=NEW.repo_id AND origin_op=NEW.origin_op))""",
    )


def refuse_downgrade(apps, schema_editor):
    if apps.get_model("hosting", "ActionForkApproval").objects.using(schema_editor.connection.alias).exists():
        raise IrreversibleError(
            "Cannot reverse 0043_actions_m8_forks while fork approvals exist; restore the pre-upgrade backup."
        )


def noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("hosting", "0042_actions_m8_queue"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ActionForkApproval",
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
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "approver",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "pull",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="hosting.pull",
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
                (
                    "revision",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="hosting.proposalrevision",
                    ),
                ),
            ],
        ),
        *guards(),
        migrations.RunPython(noop, refuse_downgrade),
    ]
