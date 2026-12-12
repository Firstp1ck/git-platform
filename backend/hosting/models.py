from django.contrib.auth.models import User
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models
from django.db.models import F, Q


class Token(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    digest = models.CharField(max_length=64, unique=True)


class Repository(models.Model):
    owner = models.ForeignKey(User, on_delete=models.PROTECT)
    name = models.CharField(max_length=64)
    ready = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["owner", "name"], name="repo_name"),
        ]


class Grant(models.Model):
    class Role(models.TextChoices):
        READER = "reader"
        WRITER = "writer"

    repo = models.ForeignKey(Repository, on_delete=models.CASCADE)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    role = models.CharField(max_length=6, choices=Role)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["repo", "user"], name="one_role"),
            models.CheckConstraint(condition=Q(role__in=["reader", "writer"]), name="valid_role"),
        ]


class Submission(models.Model):
    author = models.ForeignKey(User, on_delete=models.PROTECT)
    request_id = models.UUIDField()
    body = models.TextField(max_length=16000)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        abstract = True
        constraints = [
            models.UniqueConstraint(fields=["author", "request_id"], name="%(class)s_replay"),
        ]


class Pull(Submission):
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    number = models.PositiveIntegerField()
    title = models.CharField(max_length=200)
    base = models.TextField()
    head = models.TextField()

    class Meta(Submission.Meta):
        constraints = Submission.Meta.constraints + [
            models.UniqueConstraint(fields=["repo", "number"], name="pull_number"),
            models.CheckConstraint(condition=Q(number__gt=0), name="positive_number"),
            models.CheckConstraint(condition=~Q(base=F("head")), name="different_branches"),
        ]


class Comment(Submission):
    pull = models.ForeignKey(Pull, on_delete=models.PROTECT)
    base_oid = models.CharField(max_length=40)
    head_oid = models.CharField(max_length=40)


class Receipt(models.Model):
    author = models.ForeignKey(User, on_delete=models.PROTECT)
    request_id = models.UUIDField()
    endpoint = models.TextField()
    payload_digest = models.CharField(max_length=64)
    response = models.JSONField(encoder=DjangoJSONEncoder)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["author", "request_id"], name="collaboration_replay"),
        ]


class Message(models.Model):
    author = models.ForeignKey(User, on_delete=models.PROTECT)
    body = models.TextField(max_length=4000)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        abstract = True


class Issue(Message):
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    number = models.PositiveIntegerField()
    title = models.CharField(max_length=200)
    state = models.CharField(max_length=6, default="open")
    parent = models.ForeignKey("self", null=True, on_delete=models.PROTECT, related_name="children")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["repo", "number"], name="issue_number"),
            models.CheckConstraint(condition=Q(number__gt=0), name="positive_issue"),
            models.CheckConstraint(condition=Q(state__in=["open", "closed"]), name="issue_state"),
            models.CheckConstraint(condition=~Q(parent=F("id")), name="no_self_parent"),
        ]


class IssueBlock(models.Model):
    source = models.ForeignKey(Issue, on_delete=models.PROTECT, related_name="blocks")
    target = models.ForeignKey(Issue, on_delete=models.PROTECT, related_name="blocked_by")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["source", "target"], name="one_block"),
            models.CheckConstraint(condition=~Q(source=F("target")), name="no_self_block"),
        ]


class IssuePull(models.Model):
    issue = models.ForeignKey(Issue, on_delete=models.PROTECT)
    pull = models.ForeignKey(Pull, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["issue", "pull"], name="one_issue_pull"),
        ]


class IssueComment(Message):
    issue = models.ForeignKey(Issue, on_delete=models.PROTECT)


class ReviewThread(Message):
    pull = models.ForeignKey(Pull, on_delete=models.PROTECT)
    base_oid = models.CharField(max_length=40)
    head_oid = models.CharField(max_length=40)
    merge_base_oid = models.CharField(max_length=40)
    path = models.TextField(max_length=1024)
    side = models.CharField(max_length=3)
    line = models.PositiveBigIntegerField()
    excerpt = models.TextField(max_length=1000)
    state = models.CharField(max_length=8, default="open")

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(state__in=["open", "resolved"]), name="thread_state"
            ),
            models.CheckConstraint(condition=Q(side__in=["old", "new"]), name="thread_side"),
            models.CheckConstraint(condition=Q(line__gt=0), name="positive_thread_line"),
        ]


class Reply(Message):
    thread = models.ForeignKey(ReviewThread, on_delete=models.PROTECT)


class Notice(models.Model):
    recipient = models.ForeignKey(User, on_delete=models.PROTECT, related_name="notifications")
    actor = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    kind = models.CharField(max_length=13)
    number = models.PositiveIntegerField()
    title = models.CharField(max_length=200)
    thread = models.ForeignKey(ReviewThread, null=True, on_delete=models.PROTECT)
    created_at = models.DateTimeField()
    state = models.CharField(max_length=5, default="inbox")

    class Meta:
        indexes = [models.Index(fields=["recipient", "state", "id"])]
        constraints = [
            models.CheckConstraint(condition=~Q(actor=F("recipient")), name="no_self_notice"),
            models.CheckConstraint(condition=Q(number__gt=0), name="positive_notice_number"),
            models.CheckConstraint(condition=Q(state__in=["inbox", "done"]), name="notice_state"),
            models.CheckConstraint(
                condition=Q(kind__in=["thread", "reply"], thread__isnull=False)
                | Q(kind__in=["issue", "issue_comment", "pull", "comment"], thread__isnull=True),
                name="notice_target",
            ),
        ]
