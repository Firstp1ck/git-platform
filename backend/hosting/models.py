from django.contrib.auth.models import User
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
