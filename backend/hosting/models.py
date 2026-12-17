from django.contrib.auth.models import User
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models
from django.db.models import F, Q


class Issuance(models.Model):
    # Retained after revocation so a lost response cannot mint a second secret.
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    identifier = models.UUIDField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "identifier"], name="one_issuance"),
        ]


class Token(models.Model):
    class Scope(models.TextChoices):
        ACCOUNT = "account"
        READ = "read"
        WRITE = "write"

    scope = models.CharField(max_length=7, choices=Scope, default=Scope.ACCOUNT)
    repo = models.ForeignKey("Repository", null=True, on_delete=models.CASCADE)
    issuance = models.OneToOneField(Issuance, null=True, on_delete=models.PROTECT)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    digest = models.CharField(max_length=64, unique=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(scope="account", repo__isnull=True, issuance__isnull=True)
                | Q(scope__in=["read", "write"], repo__isnull=False, issuance__isnull=False),
                name="valid_token_scope",
            )
        ]


class Recovery(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE)
    digest = models.CharField(max_length=64, unique=True)


class Appearance(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, primary_key=True)
    version = models.PositiveBigIntegerField()
    settings = models.JSONField()

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(version__gt=0), name="appearance_saved_version"),
        ]


class Throttle(models.Model):
    bucket = models.PositiveSmallIntegerField(primary_key=True)
    started = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(bucket__lt=4096, attempts__lte=5), name="throttle_bounds"
            ),
        ]


class Repository(models.Model):
    class Visibility(models.TextChoices):
        PRIVATE = "private"
        PUBLIC = "public"

    visibility = models.CharField(max_length=7, choices=Visibility, default=Visibility.PRIVATE)
    owner = models.ForeignKey(User, on_delete=models.PROTECT)
    name = models.CharField(max_length=64)
    ready = models.BooleanField(default=False)
    visibility_version = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["owner", "name"], name="repo_name"),
            models.CheckConstraint(
                condition=Q(visibility__in=["private", "public"]), name="valid_visibility"
            ),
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


class Team(models.Model):
    repo = models.ForeignKey(Repository, on_delete=models.CASCADE)
    name = models.CharField(max_length=64)
    role = models.CharField(max_length=6, choices=Grant.Role)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["repo", "name"], name="team_name"),
            models.CheckConstraint(condition=Q(role__in=["reader", "writer"]), name="team_role"),
        ]


class TeamMember(models.Model):
    team = models.ForeignKey(Team, on_delete=models.CASCADE)
    user = models.ForeignKey(User, on_delete=models.CASCADE)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["team", "user"], name="team_member"),
        ]


class AccessRequest(models.Model):
    repo = models.ForeignKey(Repository, on_delete=models.CASCADE)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["repo", "user"], name="pending_request"),
        ]


class Audit(models.Model):
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    actor = models.ForeignKey(User, null=True, on_delete=models.PROTECT)
    action = models.CharField(max_length=200)
    subject = models.CharField(max_length=200)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["repo", "id"])]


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
    @property
    def external(self):
        # A colon cannot occur in a Git branch. Never derive a ref from this label.
        return ":" in self.head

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


class Profile(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE)
    bio = models.CharField(max_length=500)


class Star(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    repo = models.ForeignKey(Repository, on_delete=models.CASCADE)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "repo"], name="one_star")]


class Alias(models.Model):
    owner = models.ForeignKey(User, on_delete=models.PROTECT)
    name = models.CharField(max_length=64)
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["owner", "name"], name="one_alias")]


class Fork(models.Model):
    target = models.OneToOneField(Repository, on_delete=models.CASCADE)
    source = models.ForeignKey(Repository, related_name="forks", on_delete=models.PROTECT)
    owner = models.ForeignKey(User, on_delete=models.PROTECT)
    request_id = models.UUIDField()
    staging_id = models.UUIDField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["owner", "request_id"], name="fork_reservation"),
            models.CheckConstraint(condition=~Q(target=F("source")), name="distinct_fork"),
        ]


class Project(models.Model):
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    name = models.CharField(max_length=80)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["repo", "name"], name="project_name")]


class Card(models.Model):
    class Column(models.TextChoices):
        TRIAGE = "triage"
        PLANNED = "planned"
        ACTIVE = "active"
        DONE = "done"

    project = models.ForeignKey(Project, on_delete=models.CASCADE)
    issue = models.ForeignKey(Issue, null=True, on_delete=models.PROTECT)
    pull = models.ForeignKey(Pull, null=True, on_delete=models.PROTECT)
    column = models.CharField(max_length=7, choices=Column)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["project", "issue"], name="one_issue_card"),
            models.UniqueConstraint(fields=["project", "pull"], name="one_pull_card"),
            models.CheckConstraint(
                condition=Q(issue__isnull=True) ^ Q(pull__isnull=True), name="one_card_target"
            ),
            models.CheckConstraint(
                condition=Q(column__in=["triage", "planned", "active", "done"]), name="card_column"
            ),
        ]


SOURCES = ("issue", "issue_comment", "pull", "comment", "thread", "reply")


class Activity(models.Model):
    actor = models.ForeignKey(User, on_delete=models.PROTECT)
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    issue = models.OneToOneField(Issue, null=True, on_delete=models.PROTECT)
    issue_comment = models.OneToOneField(IssueComment, null=True, on_delete=models.PROTECT)
    pull = models.OneToOneField(Pull, null=True, on_delete=models.PROTECT)
    comment = models.OneToOneField(Comment, null=True, on_delete=models.PROTECT)
    thread = models.OneToOneField(ReviewThread, null=True, on_delete=models.PROTECT)
    reply = models.OneToOneField(Reply, null=True, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(
                    *[Q(**{f"{key}__isnull": key != kind for key in SOURCES}) for kind in SOURCES],
                    _connector=Q.OR,
                ),
                name="one_activity_source",
            )
        ]
        indexes = [models.Index(fields=["actor", "id"]), models.Index(fields=["repo", "id"])]


class PullLifecycle(models.Model):
    pull = models.OneToOneField(
        Pull, primary_key=True, on_delete=models.PROTECT, related_name="lifecycle"
    )
    state = models.CharField(max_length=6, default="open")
    generation = models.PositiveBigIntegerField(default=1)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(state__in=["open", "closed", "merged"]), name="pull_state"
            ),
            models.CheckConstraint(condition=Q(generation__gt=0), name="positive_generation"),
        ]


class MergePolicy(models.Model):
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    branch = models.TextField()
    version = models.PositiveBigIntegerField(default=0)
    protected = models.BooleanField(default=False)
    approvals = models.PositiveSmallIntegerField(default=0)
    checks = models.JSONField(default=list)
    queue_only = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["repo", "branch"], name="one_branch_rule"),
            models.CheckConstraint(condition=Q(approvals__lte=10), name="max_approvals"),
            models.CheckConstraint(
                condition=Q(protected=True, version__gt=0)
                | Q(protected=False, approvals=0, checks=[], queue_only=False),
                name="valid_protection",
            ),
        ]


class PinnedAction(models.Model):
    pull = models.ForeignKey(Pull, on_delete=models.PROTECT)
    actor = models.ForeignKey(User, on_delete=models.PROTECT)
    generation = models.PositiveBigIntegerField()
    base_oid = models.CharField(max_length=40)
    head_oid = models.CharField(max_length=40)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        abstract = True
        constraints = [
            models.CheckConstraint(condition=Q(generation__gt=0), name="%(class)s_generation")
        ]


class Decision(PinnedAction):
    decision = models.CharField(max_length=15)
    body = models.TextField(max_length=4000)

    class Meta(PinnedAction.Meta):
        indexes = [
            models.Index(fields=["pull", "generation", "base_oid", "head_oid", "actor", "id"])
        ]
        constraints = PinnedAction.Meta.constraints + [
            models.CheckConstraint(
                condition=Q(decision__in=["approve", "request_changes", "withdraw"]),
                name="valid_decision",
            )
        ]


class CheckReport(PinnedAction):
    producer = models.CharField(max_length=6, default="manual")
    name = models.CharField(max_length=32)
    status = models.CharField(max_length=9)

    class Meta(PinnedAction.Meta):
        indexes = [
            models.Index(fields=["pull", "generation", "base_oid", "head_oid", "name", "id"])
        ]
        constraints = PinnedAction.Meta.constraints + [
            models.CheckConstraint(
                condition=Q(
                    producer="manual", status__in=["pending", "success", "failure", "cancelled"]
                ),
                name="valid_report",
            )
        ]


ACTIVE = ("waiting", "publishing", "recovery_required")
INTENT = ("publishing", "recovery_required", "merged")


class MergeAttempt(PinnedAction):
    method = models.CharField(max_length=6)
    queued = models.BooleanField()
    status = models.CharField(max_length=20, default="waiting")
    reason = models.CharField(max_length=200, null=True)
    target_ref = models.TextField()
    source_ref = models.TextField()
    candidate_oid = models.CharField(max_length=40, null=True)
    tree_oid = models.CharField(max_length=40, null=True)
    # Historical identity must survive token deletion. Never retain the session key.
    token_id = models.PositiveBigIntegerField(null=True)
    token_digest = models.CharField(max_length=64, null=True)
    token_scope = models.CharField(max_length=7, null=True)
    token_repo_id = models.PositiveBigIntegerField(null=True)
    session_digest = models.CharField(max_length=64, null=True)

    class Meta(PinnedAction.Meta):
        indexes = [models.Index(fields=["status", "id"])]
        constraints = PinnedAction.Meta.constraints + [
            models.UniqueConstraint(
                fields=["pull"], condition=Q(status__in=ACTIVE), name="one_active_attempt"
            ),
            models.UniqueConstraint(
                fields=["pull"], condition=Q(status="merged"), name="one_merged_attempt"
            ),
            models.CheckConstraint(
                condition=Q(method__in=["merge", "squash"]), name="merge_method"
            ),
            models.CheckConstraint(
                condition=Q(
                    status__in=[
                        *ACTIVE,
                        "merged",
                        "cancelled",
                        "stale",
                        "blocked",
                        "conflict",
                        "failed",
                    ]
                ),
                name="merge_status",
            ),
            models.CheckConstraint(
                condition=Q(
                    status__in=[*INTENT, "failed"],
                    candidate_oid__isnull=False,
                    tree_oid__isnull=False,
                )
                | Q(
                    status__in=["waiting", "cancelled", "stale", "blocked", "conflict", "failed"],
                    candidate_oid__isnull=True,
                    tree_oid__isnull=True,
                ),
                name="merge_intent",
            ),
            models.CheckConstraint(
                condition=Q(
                    session_digest__isnull=False,
                    token_id__isnull=True,
                    token_digest__isnull=True,
                    token_scope__isnull=True,
                    token_repo_id__isnull=True,
                )
                | (
                    Q(
                        session_digest__isnull=True,
                        token_id__isnull=False,
                        token_id__gt=0,
                        token_digest__isnull=False,
                        token_scope__isnull=False,
                    )
                    & (
                        Q(token_scope="account", token_repo_id__isnull=True)
                        | Q(token_scope="write", token_repo_id__isnull=False)
                    )
                ),
                name="merge_credential",
            ),
        ]


class PackageToken(models.Model):
    class Scope(models.TextChoices):
        DOWNLOAD = "download"
        PUBLISH = "publish"

    scope = models.CharField(max_length=8, choices=Scope)
    repo = models.ForeignKey(Repository, on_delete=models.CASCADE)
    issuance = models.OneToOneField(Issuance, on_delete=models.PROTECT)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    digest = models.CharField(max_length=64, unique=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(scope__in=["download", "publish"]), name="package_scope"
            )
        ]


class PublishedSource(models.Model):
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    ref = models.TextField(max_length=1024)
    oid = models.CharField(max_length=40)
    commit = models.CharField(max_length=40)

    class Meta:
        abstract = True


class Release(PublishedSource):
    title = models.CharField(max_length=200)
    notes = models.TextField(max_length=16000)
    author = models.ForeignKey(User, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["repo", "ref"], name="release_tag")]


class StoredFile(models.Model):
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    author = models.ForeignKey(User, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    removed_at = models.DateTimeField(null=True)
    filename = models.CharField(max_length=120)
    size = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)
    media = models.CharField(max_length=5)
    target = models.CharField(max_length=13)
    issue = models.ForeignKey(Issue, null=True, on_delete=models.PROTECT)
    issue_comment = models.ForeignKey(IssueComment, null=True, on_delete=models.PROTECT)
    pull = models.ForeignKey(Pull, null=True, on_delete=models.PROTECT)
    comment = models.ForeignKey(Comment, null=True, on_delete=models.PROTECT)
    thread = models.ForeignKey(ReviewThread, null=True, on_delete=models.PROTECT)
    reply = models.ForeignKey(Reply, null=True, on_delete=models.PROTECT)
    release = models.ForeignKey(Release, null=True, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["release", "filename"], name="release_filename"),
            models.CheckConstraint(condition=Q(size__range=(1, 16 * 1024**2)), name="file_size"),
            models.CheckConstraint(
                condition=Q(media__in=["png", "jpeg", "webm", "mp4", "other"]), name="file_media"
            ),
        ]
        indexes = [
            models.Index(fields=["repo", "removed_at"]),
            models.Index(fields=["issue", "id"]),
            models.Index(fields=["pull", "id"]),
            models.Index(fields=["release", "id"]),
        ]


class FileContent(models.Model):
    file = models.OneToOneField(StoredFile, primary_key=True, on_delete=models.PROTECT)
    data = models.BinaryField()


class Package(PublishedSource):
    name = models.CharField(max_length=64)
    version = models.CharField(max_length=64)
    kind = models.CharField(max_length=6)
    file = models.OneToOneField(StoredFile, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["repo", "name", "version"], name="package_version"),
            models.CheckConstraint(
                condition=Q(kind="tag") | Q(kind="branch", oid=F("commit")), name="package_source"
            ),
        ]


class Workflow(models.Model):
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    author = models.ForeignKey(User, on_delete=models.PROTECT)
    name = models.CharField(max_length=32)
    version = models.PositiveBigIntegerField()
    enabled = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    definition = models.JSONField()
    expanded = models.JSONField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["repo", "name", "version"], name="workflow_version"),
        ]


class WorkflowRequirements(models.Model):
    policy = models.OneToOneField(MergePolicy, primary_key=True, on_delete=models.PROTECT)
    names = models.JSONField()


class ActionRequirements(models.Model):
    """Actions jobs a protected branch rule requires: a sorted list of `{"path", "job"}`."""

    policy = models.OneToOneField(MergePolicy, primary_key=True, on_delete=models.PROTECT)
    jobs = models.JSONField()
    # Queued merges publish only a candidate whose merge_group runs passed the same jobs.
    queue = models.BooleanField(default=False)


class DispatchToken(models.Model):
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    workflow = models.ForeignKey(Workflow, on_delete=models.PROTECT)
    user = models.ForeignKey(User, on_delete=models.PROTECT)
    digest = models.CharField(max_length=64, unique=True)
    issuance = models.OneToOneField(Issuance, on_delete=models.PROTECT)
    revoked = models.BooleanField(default=False)


EXECUTING = ("running", "cancelling", "recovery_required")
UNFINISHED = ("waiting", *EXECUTING)
FINISHED = ("success", "failed", "cancelled", "blocked", "stale")


class Run(models.Model):
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    workflow = models.ForeignKey(Workflow, on_delete=models.PROTECT)
    trigger = models.CharField(max_length=10)
    retry_of = models.ForeignKey("self", null=True, on_delete=models.PROTECT)
    ref = models.TextField()
    oid = models.CharField(max_length=40)
    pull = models.ForeignKey(Pull, null=True, on_delete=models.PROTECT)
    generation = models.PositiveBigIntegerField(null=True)
    base_oid = models.CharField(max_length=40, null=True)
    slot = models.PositiveBigIntegerField(null=True)

    actor = models.ForeignKey(User, on_delete=models.PROTECT)
    authority = models.CharField(max_length=10)
    session_digest = models.CharField(max_length=64, null=True)
    token_id = models.PositiveBigIntegerField(null=True)
    token_digest = models.CharField(max_length=64, null=True)
    token_scope = models.CharField(max_length=7, null=True)
    token_repo_id = models.PositiveBigIntegerField(null=True)
    dispatch = models.ForeignKey(DispatchToken, null=True, on_delete=models.PROTECT)

    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True)
    finished_at = models.DateTimeField(null=True)
    status = models.CharField(max_length=20, default="waiting")
    reason = models.CharField(max_length=20, null=True)
    steps = models.JSONField()
    cancel_requested = models.BooleanField(default=False)
    claim = models.CharField(max_length=32, null=True, unique=True)
    workspace = models.TextField(null=True)
    step_index = models.PositiveSmallIntegerField(null=True)
    unit = models.TextField(null=True)
    cgroup = models.TextField(null=True)
    launch = models.CharField(max_length=10, null=True)
    invocation = models.CharField(max_length=32, null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["repo"], condition=Q(status__in=EXECUTING), name="one_execution"
            ),
            models.UniqueConstraint(fields=["workflow", "slot"], name="one_schedule_slot"),
        ]
        indexes = [
            models.Index(fields=["repo", "status", "id"]),
            models.Index(fields=["workflow", "pull", "generation", "base_oid", "oid", "id"]),
            models.Index(fields=["repo", "finished_at"]),
        ]


class RunLog(models.Model):
    run = models.OneToOneField(Run, primary_key=True, on_delete=models.PROTECT)
    chunks = models.JSONField()
    truncated = models.BooleanField()


class RunArtifact(models.Model):
    """A stored output of exactly one producer: a native `Run` step, or an Actions upload whose
    `reservation` names the job. Actions rows leave `step` empty and `space` unset."""

    run = models.ForeignKey(Run, null=True, on_delete=models.PROTECT)
    reservation = models.OneToOneField(
        "ArtifactReservation", null=True, on_delete=models.PROTECT, related_name="artifact"
    )
    space = models.ForeignKey("Space", null=True, on_delete=models.PROTECT)
    step = models.CharField(max_length=32)
    filename = models.CharField(max_length=120)
    sha256 = models.CharField(max_length=64)
    size = models.PositiveIntegerField()
    expires_at = models.DateTimeField(db_index=True)
    purged = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["run", "filename"], name="artifact_name"),
            models.UniqueConstraint(fields=["run", "step"], name="artifact_step"),
            models.CheckConstraint(
                condition=Q(size__gte=1, size__lte=8 * 1024**2), name="artifact_size"
            ),
            models.CheckConstraint(
                condition=Q(run__isnull=False, reservation__isnull=True)
                | Q(run__isnull=True, reservation__isnull=False),
                name="artifact_producer",
            ),
        ]


ARTIFACT_RESERVATION_STATES = ("open", "finalized", "abandoned")


class ArtifactReservation(models.Model):
    """Space an Actions job holds while it uploads one artifact. An open reservation counts its
    `max_size` and one file against the repository quota; finalizing swaps it for its artifact
    row. The token names its private staging and installed files; no client name reaches a path."""

    repo = models.ForeignKey(Repository, on_delete=models.PROTECT, related_name="+")
    job = models.ForeignKey("ActionJob", on_delete=models.PROTECT, related_name="+")
    name = models.CharField(max_length=120)
    token = models.CharField(max_length=32, unique=True)
    max_size = models.PositiveIntegerField()
    # The declared media type. Artifact version 7 uploads a single file unzipped under its own
    # type; only `application/zip` is checked as an archive, and downloads serve this type.
    content_type = models.CharField(max_length=127, default="application/zip")
    state = models.CharField(
        max_length=16, default="open", choices=[(s, s) for s in ARTIFACT_RESERVATION_STATES]
    )
    created_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    closed_at = models.DateTimeField(null=True)
    # Staged blocks in upload order as [block_id, size] pairs; Put Block List must name them all.
    blocks = models.JSONField(default=list)

    class Meta:
        # A name is unique among an attempt's open uploads and live artifacts. That spans jobs,
        # so the store checks it in its write transaction and reservation_insert enforces it.
        constraints = [
            models.CheckConstraint(
                condition=Q(max_size__gte=1, max_size__lte=8 * 1024**2), name="reservation_size"
            ),
            models.CheckConstraint(
                condition=Q(state__in=ARTIFACT_RESERVATION_STATES), name="reservation_state"
            ),
            models.CheckConstraint(
                condition=Q(state="open", closed_at__isnull=True)
                | (~Q(state="open") & Q(closed_at__isnull=False)),
                name="reservation_closed",
            ),
        ]
        indexes = [models.Index(fields=["state", "expires_at"])]


class ActionArtifactDependency(models.Model):
    """One Actions job's successful download of another job's artifact from its own run.

    Written once per consumer and artifact, after the final access check of a runtime GET and
    before the bytes are released. A selected or failed rerun that keeps the producer refuses with
    `actions_rerun_requires_full` when a recorded input is no longer available. Rows hold
    identities only, never bytes, URLs or credentials, and outlive retention purges; SQL triggers
    (migration 0050) keep them append-only and bound to a real execution of the same run.
    """

    consumer = models.ForeignKey("ActionJob", on_delete=models.PROTECT, related_name="+")
    artifact = models.ForeignKey(RunArtifact, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["consumer", "artifact"], name="one_action_artifact_dependency"),
        ]


CACHE_ENTRY_STATES = ("open", "finalized", "abandoned", "evicted")


class CacheEntry(models.Model):
    """One Actions dependency cache entry: an archive saved under a key and version in one scope
    (a branch, tag or pull request merge ref) of a repository. The first writer of a live key and
    version wins; a finalized entry is immutable apart from its last use. The token names the
    private file; no client key reaches a path."""

    repo = models.ForeignKey(Repository, on_delete=models.PROTECT, related_name="+")
    job = models.ForeignKey("ActionJob", on_delete=models.PROTECT, related_name="+")
    scope = models.CharField(max_length=255)
    key = models.CharField(max_length=512)
    version = models.CharField(max_length=64)
    token = models.CharField(max_length=32, unique=True)
    state = models.CharField(max_length=16, default="open", choices=[(s, s) for s in CACHE_ENTRY_STATES])
    size = models.PositiveIntegerField(null=True)
    sha256 = models.CharField(max_length=64, default="")
    created_at = models.DateTimeField()
    # The upload deadline of an open entry.
    expires_at = models.DateTimeField()
    finalized_at = models.DateTimeField(null=True)
    used_at = models.DateTimeField(null=True)
    closed_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["repo", "scope", "key", "version"],
                condition=Q(state__in=("open", "finalized")),
                name="cache_entry_live",
            ),
            models.CheckConstraint(condition=Q(state__in=CACHE_ENTRY_STATES), name="cache_entry_state"),
            models.CheckConstraint(
                condition=Q(state__in=("open", "finalized"), closed_at__isnull=True)
                | Q(state__in=("abandoned", "evicted"), closed_at__isnull=False),
                name="cache_entry_closed",
            ),
            # A finalized entry, and an entry evicted from it, keep the metadata finalization sealed.
            models.CheckConstraint(
                condition=Q(state__in=("open", "abandoned"))
                | Q(size__isnull=False, finalized_at__isnull=False, used_at__isnull=False),
                name="cache_entry_sealed",
            ),
        ]
        indexes = [
            models.Index(fields=["repo", "scope", "version", "state"]),
            models.Index(fields=["state", "used_at"]),
        ]


ACTION_VARIABLE_VALUE_BYTES = 48 * 1024
ACTION_VARIABLE_NAME_LENGTH = 128
ACTION_VARIABLES_PER_REPO = 500


class ActionSettingsClock(models.Model):
    """Repository-wide revision of Actions settings. Each settings write takes the next revision
    as the written row's version, so a version never repeats for a name: a client holding the
    version of a deleted row cannot change a later row that reuses its name."""

    repo = models.OneToOneField(Repository, on_delete=models.PROTECT, related_name="+")
    revision = models.PositiveBigIntegerField()

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(revision__gte=1), name="action_settings_clock_revision"),
        ]


class ActionVariable(models.Model):
    """One repository variable for the Actions `vars` context. Names are stored upper-cased
    because GitHub compares them case-insensitively. Values are configuration, not secrets: they
    reach logs unmasked. Each write sets the version to the repository's next settings revision;
    clients send it back to replace or delete, so two administrators cannot overwrite each other
    unseen."""

    repo = models.ForeignKey(Repository, on_delete=models.PROTECT, related_name="+")
    name = models.CharField(max_length=ACTION_VARIABLE_NAME_LENGTH)
    value = models.TextField()
    version = models.PositiveIntegerField()
    updated_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["repo", "name"], name="action_variable_name"),
            models.CheckConstraint(condition=Q(version__gte=1), name="action_variable_version"),
        ]


ACTION_SECRETS_PER_SCOPE = 100
ACTION_SECRET_KEY_ID_LENGTH = 32
ACTION_SECRET_NONCE_BYTES = 12
ACTION_SECRET_TAG_BYTES = 16


class ActionSecret(models.Model):
    """One repository secret, stored only as AES-256-GCM ciphertext under the operator's key
    `key_id`. Names follow the variable rules. Each value write sets the version to the
    repository's next settings revision, which the ciphertext's associated data names, so a
    ciphertext copied to another row or version fails to decrypt. A key rotation re-encrypts the
    same value and keeps the version, updater and update time."""

    repo = models.ForeignKey(Repository, on_delete=models.PROTECT, related_name="+")
    name = models.CharField(max_length=ACTION_VARIABLE_NAME_LENGTH)
    version = models.PositiveBigIntegerField()
    key_id = models.CharField(max_length=ACTION_SECRET_KEY_ID_LENGTH)
    nonce = models.BinaryField(max_length=ACTION_SECRET_NONCE_BYTES)
    ciphertext = models.BinaryField(max_length=ACTION_VARIABLE_VALUE_BYTES + ACTION_SECRET_TAG_BYTES)
    updated_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["repo", "name"], name="action_secret_name"),
            models.CheckConstraint(condition=Q(version__gte=1), name="action_secret_version"),
        ]


class DispatchReceipt(models.Model):
    token = models.ForeignKey(DispatchToken, on_delete=models.PROTECT)
    request_id = models.UUIDField()
    payload_digest = models.CharField(max_length=64)
    run = models.OneToOneField(Run, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["token", "request_id"], name="dispatch_request"),
        ]


class Observation(models.Model):
    workflow = models.ForeignKey(Workflow, on_delete=models.PROTECT)
    source = models.BigIntegerField()
    pin = models.TextField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["workflow", "source"], name="observed_source"),
        ]


class ScanCursor(models.Model):
    repo = models.OneToOneField(Repository, primary_key=True, on_delete=models.PROTECT)
    workflow_id = models.PositiveBigIntegerField()
    source = models.BigIntegerField()


class RunAudience(models.Model):
    run = models.OneToOneField(Run, primary_key=True, on_delete=models.PROTECT)
    version = models.PositiveBigIntegerField()


class MergeAudience(models.Model):
    attempt = models.OneToOneField(MergeAttempt, primary_key=True, on_delete=models.PROTECT)
    version = models.PositiveBigIntegerField()


class Subscription(models.Model):
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    owner = models.ForeignKey(User, on_delete=models.PROTECT)
    name = models.CharField(max_length=32)
    generation = models.PositiveIntegerField()
    origin = models.CharField(max_length=261)
    revision = models.CharField(max_length=64)
    events = models.JSONField()
    visibility = models.CharField(max_length=7)
    visibility_version = models.PositiveBigIntegerField()
    removed = models.BooleanField(default=False)
    missed = models.PositiveBigIntegerField(default=0)
    last_missed_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["repo", "name"], condition=Q(removed=False), name="one_subscription"
            ),
        ]


EVENTS = ("issue.opened", "pull.opened", "pull.merged", "release.published", "run.completed")
DELIVERY_STATES = ("waiting", "sending", "delivered", "failed", "stopped")


class Delivery(models.Model):
    hook = models.ForeignKey(Subscription, on_delete=models.PROTECT)
    delivery = models.UUIDField(unique=True)
    event = models.CharField(max_length=20)
    subject_id = models.PositiveBigIntegerField()
    oid = models.CharField(max_length=40, null=True)
    occurred_at = models.DateTimeField()
    body = models.TextField()
    status = models.CharField(max_length=10, default="waiting")
    next_at = models.DateTimeField(null=True)
    attempt_count = models.PositiveSmallIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["hook", "event", "subject_id"], name="one_delivery"),
            models.CheckConstraint(
                condition=Q(status__in=DELIVERY_STATES, event__in=EVENTS, attempt_count__lte=4),
                name="delivery_limits",
            ),
            models.CheckConstraint(
                condition=Q(status="waiting", next_at__isnull=False, attempt_count__lt=4)
                | (~Q(status="waiting") & Q(next_at__isnull=True)),
                name="delivery_schedule",
            ),
        ]
        indexes = [models.Index(fields=["hook", "status", "next_at"])]


class DeliveryAttempt(models.Model):
    delivery = models.ForeignKey(Delivery, on_delete=models.PROTECT, related_name="attempts")
    number = models.PositiveSmallIntegerField()
    started_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True)
    outcome = models.CharField(max_length=12, default="sending")
    http_status = models.PositiveSmallIntegerField(null=True)
    # The attempt's original disposition survives manual rescheduling and revocation.
    result = models.CharField(max_length=10, default="sending")
    retry_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["delivery", "number"], name="one_delivery_attempt"),
            models.CheckConstraint(
                condition=Q(
                    number__range=(1, 4),
                    result__in=DELIVERY_STATES,
                    outcome__in=(
                        "sending",
                        "accepted",
                        "rejected",
                        "timeout",
                        "transport",
                        "interrupted",
                    ),
                ),
                name="attempt_limits",
            ),
        ]


MODES = ("decline", "hold", "allow")
CONTRIBUTION_STATES = ("pending", "accepted", "rejected")


class ContributionPolicy(models.Model):
    repo = models.OneToOneField(Repository, on_delete=models.PROTECT, primary_key=True)
    version = models.PositiveBigIntegerField(default=0)
    mode = models.CharField(max_length=7, default="hold")

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(mode__in=MODES), name="contribution_policy_mode")
        ]


class Contribution(models.Model):
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    sponsor = models.ForeignKey(User, on_delete=models.PROTECT)
    token_id = models.PositiveBigIntegerField(null=True)
    token_scope = models.CharField(max_length=7, null=True)
    token_repo_id = models.PositiveBigIntegerField(null=True)
    credential_digest = models.CharField(max_length=64)
    visibility = models.CharField(max_length=7)
    visibility_version = models.PositiveBigIntegerField()
    version = models.PositiveBigIntegerField()
    tool = models.CharField(max_length=32)
    kind = models.CharField(max_length=5)
    title = models.CharField(max_length=200)
    body = models.TextField()
    base = models.TextField(null=True)
    head = models.TextField(null=True)
    base_oid = models.CharField(max_length=40, null=True)
    head_oid = models.CharField(max_length=40, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    state = models.CharField(max_length=8, default="pending")
    number = models.PositiveIntegerField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["repo", "kind", "number"], name="one_attribution"),
            models.CheckConstraint(
                condition=Q(kind__in=("issue", "pull"), state__in=CONTRIBUTION_STATES),
                name="contribution_states",
            ),
            models.CheckConstraint(
                condition=Q(state="accepted", number__isnull=False, number__gt=0)
                | Q(state__in=("pending", "rejected"), number__isnull=True),
                name="accepted_subject",
            ),
        ]
        indexes = [models.Index(fields=["repo", "state", "sponsor"])]


class AdvicePolicy(models.Model):
    repo = models.OneToOneField(Repository, on_delete=models.PROTECT, primary_key=True)
    version = models.PositiveBigIntegerField(default=0)
    routes = models.JSONField(default=list)


class Advice(Submission):
    pull = models.ForeignKey(Pull, on_delete=models.PROTECT)
    route = models.CharField(max_length=32)
    model = models.CharField(max_length=100)
    generation = models.PositiveBigIntegerField()
    base_oid = models.CharField(max_length=40)
    head_oid = models.CharField(max_length=40)


class PinVersion(models.Model):
    user = models.OneToOneField(User, primary_key=True, on_delete=models.PROTECT)
    version = models.PositiveBigIntegerField()
    # SQLite consumes and clears the ordered IDs in the same UPDATE.
    replacement = models.JSONField(null=True)


class Pin(models.Model):
    editor = models.ForeignKey(PinVersion, on_delete=models.PROTECT)
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    slot = models.PositiveSmallIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["editor", "repo"], name="one_pin"),
            models.UniqueConstraint(fields=["editor", "slot"], name="one_pin_slot"),
            models.CheckConstraint(condition=Q(slot__range=(1, 12)), name="pin_slot"),
        ]


class LatestChange(models.Model):
    repo = models.OneToOneField(Repository, primary_key=True, on_delete=models.CASCADE)
    at = models.DateTimeField()
    kind = models.CharField(max_length=13)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(kind__in=["push", "merge", "release", *SOURCES]), name="change_kind"
            )
        ]


class PendingReceive(models.Model):
    repo = models.OneToOneField(Repository, primary_key=True, on_delete=models.PROTECT)
    baseline = models.CharField(max_length=64, null=True)
    started = models.DateTimeField(auto_now_add=True)


class PublicationStart(models.Model):
    attempt = models.OneToOneField(MergeAttempt, primary_key=True, on_delete=models.PROTECT)
    started = models.DateTimeField(auto_now_add=True)


class Estimate(models.Model):
    repo = models.OneToOneField(Repository, primary_key=True, on_delete=models.CASCADE)
    visibility_version = models.PositiveBigIntegerField()
    tip = models.CharField(max_length=40)


class LanguageCount(models.Model):
    estimate = models.ForeignKey(Estimate, on_delete=models.CASCADE)
    language = models.CharField(max_length=10)
    files = models.PositiveIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["estimate", "language"], name="one_language_count"),
            models.CheckConstraint(condition=Q(files__gt=0), name="positive_file_count"),
        ]


class Community(models.Model):
    repo = models.OneToOneField(Repository, on_delete=models.PROTECT, primary_key=True)
    outside = models.BooleanField(default=False)
    version = models.PositiveBigIntegerField(default=0)


class Discussion(Message):
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    number = models.PositiveIntegerField()
    category = models.CharField(max_length=7)
    title = models.CharField(max_length=200)
    state = models.CharField(max_length=6, default="open")
    version = models.PositiveBigIntegerField(default=0)
    hidden = models.BooleanField(default=False)
    answer = models.ForeignKey(
        "DiscussionReply", null=True, related_name="+", on_delete=models.PROTECT
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["repo", "number"], name="discussion_number"),
        ]
        indexes = [models.Index(fields=["repo", "author", "created_at"])]


class DiscussionReply(Message):
    topic = models.ForeignKey(Discussion, on_delete=models.PROTECT, related_name="messages")
    hidden = models.BooleanField(default=False)

    class Meta:
        indexes = [models.Index(fields=["author", "created_at"])]


class CommunityNotice(models.Model):
    recipient = models.ForeignKey(User, related_name="+", on_delete=models.PROTECT)
    actor = models.ForeignKey(User, on_delete=models.PROTECT)
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    kind = models.CharField(max_length=16)
    number = models.PositiveIntegerField()
    topic = models.ForeignKey(Discussion, null=True, on_delete=models.PROTECT)
    reply = models.ForeignKey(DiscussionReply, null=True, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["recipient", "id"])]


class ProposalRevision(models.Model):
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    pull = models.ForeignKey(Pull, related_name="revisions", on_delete=models.PROTECT)
    fork = models.ForeignKey(Fork, on_delete=models.PROTECT)
    branch = models.TextField()
    generation = models.PositiveBigIntegerField()
    base_oid = models.CharField(max_length=40)
    head_oid = models.CharField(max_length=40)
    ref = models.TextField()
    size = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)
    pack = models.BinaryField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["pull", "generation"], name="proposal_generation"),
            models.UniqueConstraint(fields=["repo", "ref"], name="proposal_ref"),
            models.UniqueConstraint(
                fields=["repo"], condition=Q(pack__isnull=False), name="pending_proposal"
            ),
        ]


class RepositoryMode(models.Model):
    repo = models.OneToOneField(
        Repository, primary_key=True, on_delete=models.CASCADE, related_name="mode_record"
    )
    mode = models.CharField(max_length=7)
    version = models.PositiveBigIntegerField(default=1)
    store = models.CharField(max_length=32, unique=True, null=True)
    branches = models.JSONField(default=list)
    paths = models.JSONField(default=list)
    move = models.JSONField(null=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(version__gt=0)
                & (
                    Q(mode="hybrid", store__isnull=False)
                    | Q(mode__in=["private", "public"], store__isnull=True)
                ),
                name="valid_repository_mode",
            ),
        ]


class HybridWriter(models.Model):
    repo = models.ForeignKey(Repository, on_delete=models.CASCADE)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    delegated = models.BooleanField(default=False)
    acknowledged = models.PositiveBigIntegerField(default=0)

    class Meta:
        unique_together = ("repo", "user")


class Space(models.Model):
    id = models.CharField(primary_key=True, max_length=32)
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    name = models.CharField(max_length=80)
    version = models.PositiveBigIntegerField(default=1)
    sealed = models.BooleanField(default=False)
    provisioned = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(version__gt=0), name="positive_space_version")
        ]


class SpaceSeat(models.Model):
    space = models.ForeignKey(Space, on_delete=models.CASCADE)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    role = models.CharField(max_length=11)
    source = models.CharField(max_length=68)
    membership = models.ForeignKey(TeamMember, on_delete=models.CASCADE, null=True)

    class Meta:
        unique_together = ("space", "user", "source")
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(role="manager", source="delegation", membership=None)
                    | (
                        Q(role__in=["viewer", "reviewer", "contributor"])
                        & (Q(source="direct", membership=None) | Q(membership__isnull=False))
                    )
                ),
                name="valid_space_seat",
            ),
        ]


class SpacePublisher(models.Model):
    seat = models.ForeignKey(SpaceSeat, on_delete=models.CASCADE)
    base = models.CharField(max_length=255)

    class Meta:
        unique_together = ("seat", "base")


class SpacePlan(models.Model):
    id = models.CharField(primary_key=True, max_length=32)
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    actor = models.ForeignKey(User, on_delete=models.PROTECT)
    decision = models.JSONField()
    sha256 = models.CharField(max_length=64)
    expires_at = models.DateTimeField()
    receipt = models.OneToOneField(Receipt, null=True, on_delete=models.PROTECT)


class SpaceAudit(models.Model):
    space = models.ForeignKey(Space, on_delete=models.PROTECT)
    actor = models.ForeignKey(User, null=True, on_delete=models.PROTECT)
    action = models.CharField(max_length=64)
    detail = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)


class SpaceItem(models.Model):
    space = models.ForeignKey(Space, on_delete=models.PROTECT)
    number = models.PositiveIntegerField()

    class Meta:
        abstract = True
        unique_together = ("space", "number")
        constraints = [models.CheckConstraint(condition=Q(number__gt=0), name="%(class)s_positive")]


class SpaceToken(SpaceItem):
    user = models.ForeignKey(User, on_delete=models.PROTECT)
    issuance = models.OneToOneField(Issuance, on_delete=models.PROTECT)
    digest = models.CharField(max_length=64, unique=True)
    scope = models.CharField(max_length=5)
    version = models.PositiveBigIntegerField()
    revoked = models.BooleanField(default=False)

    class Meta(SpaceItem.Meta):
        constraints = SpaceItem.Meta.constraints + [
            models.CheckConstraint(
                condition=Q(scope__in=["read", "write"], version__gt=0),
                name="space_credential_scope",
            )
        ]


class SpaceFile(SpaceItem):
    author = models.ForeignKey(User, on_delete=models.PROTECT)
    filename = models.CharField(max_length=120)
    size = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)
    content = models.BinaryField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    removed_at = models.DateTimeField(null=True)

    class Meta(SpaceItem.Meta):
        constraints = SpaceItem.Meta.constraints + [
            models.CheckConstraint(
                condition=Q(size__gt=0, size__lte=16777216)
                & (
                    Q(content__isnull=False, removed_at=None)
                    | Q(content=None, removed_at__isnull=False)
                ),
                name="space_file_content",
            )
        ]


class SpacePull(SpaceItem):
    author = models.ForeignKey(User, on_delete=models.PROTECT)
    title = models.CharField(max_length=200)
    body = models.TextField()
    base = models.CharField(max_length=255)
    head = models.CharField(max_length=255)
    state = models.CharField(max_length=6, default="open")
    generation = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta(SpaceItem.Meta):
        constraints = SpaceItem.Meta.constraints + [
            models.CheckConstraint(
                condition=~Q(base=F("head"))
                & Q(state__in=["open", "closed", "merged"], generation__gt=0),
                name="space_pull_state",
            )
        ]


class SpaceComment(SpaceItem):
    pull = models.ForeignKey(SpacePull, on_delete=models.PROTECT)
    author = models.ForeignKey(User, on_delete=models.PROTECT)
    action = models.CharField(max_length=15)
    body = models.TextField()
    generation = models.PositiveIntegerField()
    base_oid = models.CharField(max_length=40)
    head_oid = models.CharField(max_length=40)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta(SpaceItem.Meta):
        constraints = SpaceItem.Meta.constraints + [
            models.CheckConstraint(
                condition=Q(action__in=["comment", "approve", "request_changes"], generation__gt=0),
                name="space_review_action",
            )
        ]


class SpaceRule(SpaceItem):
    publisher = models.ForeignKey(User, on_delete=models.PROTECT)
    branch = models.CharField(max_length=255)
    base = models.CharField(max_length=255)
    paths = models.JSONField()
    pushers = models.JSONField()
    additions = models.BooleanField()
    deletions = models.BooleanField()
    active = models.BooleanField(default=True)
    baseline = models.CharField(max_length=40)
    target = models.CharField(max_length=40)
    review = models.CharField(max_length=64, unique=True)
    pull = models.OneToOneField(Pull, on_delete=models.PROTECT, null=True)

    class Meta(SpaceItem.Meta):
        constraints = SpaceItem.Meta.constraints + [
            models.UniqueConstraint(
                fields=["space", "branch"], condition=Q(active=True), name="one_active_publication"
            )
        ]


class PrivateCommit(models.Model):
    oid = models.CharField(max_length=40, primary_key=True)
    space = models.ForeignKey(Space, on_delete=models.PROTECT)


class GatewayUpdate(models.Model):
    """The original receive and its optional one-to-one public delivery."""

    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    space = models.ForeignKey(Space, on_delete=models.PROTECT, null=True)
    sequence = models.PositiveBigIntegerField()
    actor = models.ForeignKey(User, on_delete=models.PROTECT)
    credential = models.CharField(max_length=80)
    mode_version = models.PositiveBigIntegerField()
    version = models.PositiveBigIntegerField()
    branch = models.CharField(max_length=255)
    old = models.CharField(max_length=40)
    oid = models.CharField(max_length=40)
    pack = models.BinaryField(null=True)
    digest = models.CharField(max_length=64)
    merge = models.ForeignKey(SpacePull, on_delete=models.PROTECT, null=True)
    submission = models.JSONField(null=True)
    rule = models.ForeignKey(SpaceRule, on_delete=models.PROTECT, null=True)
    state = models.CharField(max_length=20)
    detail = models.TextField(default="")
    public_oid = models.CharField(max_length=40, null=True)
    parent = models.CharField(max_length=40, null=True)
    public_pack = models.BinaryField(null=True)
    public_digest = models.CharField(max_length=64, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["space", "sequence"], name="space_sequence"),
            models.UniqueConstraint(
                fields=["repo", "sequence"], condition=Q(space=None), name="public_sequence"
            ),
            models.UniqueConstraint(
                fields=["space"], condition=Q(state="receiving"), name="one_space_receive"
            ),
            models.UniqueConstraint(
                fields=["repo"],
                condition=Q(state="receiving", space=None),
                name="one_public_receive",
            ),
            models.UniqueConstraint(
                fields=["repo"],
                condition=Q(state__in=["authorized", "installed"]),
                name="one_disclosure",
            ),
            models.CheckConstraint(
                condition=Q(sequence__gt=0)
                & (
                    Q(state="receiving", pack__isnull=False)
                    | Q(
                        state__in=[
                            "private",
                            "direct",
                            "unchanged",
                            "pending",
                            "held",
                            "authorized",
                            "installed",
                            "published",
                            "recovery_required",
                        ],
                        pack=None,
                    )
                ),
                name="gateway_receive_state",
            ),
            models.CheckConstraint(
                condition=(
                    Q(state__in=["receiving", "private", "direct"])
                    | Q(rule__isnull=False, space__isnull=False)
                ),
                name="gateway_has_rule",
            ),
        ]


class HybridMerge(models.Model):
    attempt = models.OneToOneField(MergeAttempt, primary_key=True, on_delete=models.PROTECT)
    digest = models.CharField(max_length=64)
    pack = models.BinaryField()


MIRROR_STATES = (
    "preview_queued",
    "checking",
    "review",
    "sync_queued",
    "syncing",
    "active",
    "paused",
    "removed",
)
MIRROR_RESULTS = (
    "none",
    "preview",
    "synced",
    "unchanged",
    "verified",
    "conflict",
    "protected",
    "not_empty",
    "missing_source",
    "unavailable",
    "remote_error",
    "limit",
    "interrupted",
    "uncertain",
    "restored",
)


class Mirror(models.Model):
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    owner = models.ForeignKey(User, on_delete=models.PROTECT)
    mode = models.CharField(max_length=7)
    mode_version = models.PositiveBigIntegerField()
    visibility_version = models.PositiveBigIntegerField()
    store = models.CharField(max_length=32, null=True)
    direction = models.CharField(max_length=4)
    policy = models.CharField(max_length=8)
    branches = models.JSONField(default=list)
    tags = models.BooleanField()
    interval = models.PositiveIntegerField()
    on_push = models.BooleanField()
    remote = models.CharField(max_length=32)
    url = models.CharField(max_length=520)
    canonical = models.CharField(max_length=520)
    revision = models.CharField(max_length=64)
    credential = models.CharField(max_length=32, default="")
    version = models.PositiveBigIntegerField(default=1)
    state = models.CharField(max_length=16, default="preview_queued")
    result = models.CharField(max_length=16, default="none")
    checked_at = models.DateTimeField(null=True)
    next_at = models.DateTimeField(null=True)
    total = models.PositiveIntegerField(default=0)
    changes = models.JSONField(default=list)
    baseline = models.JSONField(null=True)
    review = models.JSONField(null=True)
    first_sync = models.BooleanField(default=False)
    approval = models.CharField(max_length=64, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["repo", "canonical"], condition=~Q(state="removed"), name="mirror_url"
            ),
            models.CheckConstraint(
                condition=Q(
                    version__range=(1, 2**53 - 1),
                    mode_version__range=(1, 2**53 - 1),
                    visibility_version__lte=2**53 - 1,
                    policy__in=("exact", "preserve"),
                    interval__in=(0, 3600, 21600, 86400),
                    state__in=MIRROR_STATES,
                    result__in=MIRROR_RESULTS,
                )
                & (Q(direction="push") | Q(direction="pull", on_push=False) & ~Q(mode="hybrid"))
                & (
                    Q(mode="hybrid", store__isnull=False)
                    | Q(mode__in=("private", "public"), store__isnull=True)
                )
                & (Q(remote="") | Q(credential=""))
                & (
                    Q(state="review", review__isnull=False, result="preview")
                    | ~Q(state="review") & Q(review__isnull=True)
                )
                & (
                    Q(state__in=("active", "sync_queued", "syncing")) & ~Q(approval="")
                    | ~Q(state__in=("active", "sync_queued", "syncing")) & Q(approval="")
                )
                & (Q(state="active", baseline__isnull=False) | ~Q(state="active"))
                & (
                    Q(state="active", interval__gt=0, next_at__isnull=False)
                    | ~Q(state="active", interval__gt=0) & Q(next_at__isnull=True)
                ),
                name="valid_mirror",
            ),
        ]


class MirrorAttempt(models.Model):
    mirror = models.ForeignKey(Mirror, on_delete=models.PROTECT, related_name="attempts")
    version = models.PositiveBigIntegerField()
    plan = models.JSONField()
    approval = models.CharField(max_length=64)
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True)
    outcome = models.CharField(max_length=16, default="pending")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["mirror"], condition=Q(outcome="pending"), name="pending_mirror_attempt"
            ),
            models.UniqueConstraint(fields=["mirror", "version"], name="mirror_attempt_version"),
            models.CheckConstraint(
                condition=Q(version__gt=0)
                & (
                    Q(outcome="pending", finished_at__isnull=True)
                    | Q(
                        outcome__in=("synced", "interrupted", "uncertain", "verified"),
                        finished_at__isnull=False,
                    )
                ),
                name="valid_mirror_attempt",
            ),
        ]


ACTION_PIN_KINDS = ("local_action", "local_workflow", "remote_action")
ACTION_PIN_AUTHORITIES = ("repository", "reviewed_pin")
ACTION_ATTEMPT_STATUSES = (
    "pending",
    "rejected",
    "invalidated",
    "waiting",
    "leased",
    "running",
    "cleaning",
    "cancelling",
    "recovery_required",
    "succeeded",
    "failed",
    "cancelled",
)
ACTION_TRIGGER_KINDS = ("automatic", "manual")
ACTION_POOL_TRUST_CLASSES = ("standard", "isolated")
ACTION_POOL_EGRESS_POLICIES = ("deny", "gateway_only")
ACTION_JOB_STATUSES = (
    "waiting",
    "leased",
    "running",
    "cleaning",
    "cancelling",
    "recovery_required",
    "succeeded",
    "failed",
    "cancelled",
    "skipped",
)
ACTION_JOB_CONCLUSIONS = ("", "success", "failure", "cancelled", "skipped")
ACTION_CLAIM_STATUSES = (
    "leased",
    "running",
    "cleaning",
    "cancelling",
    "recovery_required",
    "completed",
    "failed",
    "cancelled",
    "fenced",
)
ACTION_STEP_PHASES = ("setup", "main", "post", "cleanup")
ACTION_STEP_STATUSES = ("pending", "running", "completed", "skipped", "failed", "cancelled")
ACTION_OBSERVATION_KINDS = (
    "launch_ack",
    "step_start",
    "step_end",
    "step_skip",
    "heartbeat",
    "cleanup_proof",
    "cancel_ack",
    "complete",
)


class ActionDefinition(models.Model):
    """Immutable validated snapshot of one `.github/workflows/*.yml|.yaml` root and dependency closure."""

    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    path = models.CharField(max_length=255)
    source_commit = models.CharField(max_length=40)
    root_bytes = models.BinaryField()
    root_sha256 = models.CharField(max_length=64)
    graph_sha256 = models.CharField(max_length=64)
    approval_fingerprint = models.CharField(max_length=64, db_index=True)
    files = models.JSONField()
    triggers = models.JSONField()
    runner_pools = models.JSONField()
    max_permissions = models.JSONField()
    limits = models.JSONField()
    engine_revision = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["repo", "path", "source_commit", "graph_sha256"],
                name="action_definition_unique",
            ),
        ]
        indexes = [
            models.Index(fields=["repo", "path", "approval_fingerprint"]),
        ]


class ActionPin(models.Model):
    """Immutable dependency pin captured for an ActionDefinition."""

    definition = models.ForeignKey(ActionDefinition, on_delete=models.PROTECT, related_name="pins")
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    call_path = models.CharField(max_length=255)
    kind = models.CharField(max_length=20)
    requested_ref = models.CharField(max_length=255)
    resolved_ref = models.CharField(max_length=255)
    content_sha256 = models.CharField(max_length=64, default="")
    source_authority = models.CharField(max_length=20)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["definition", "call_path", "requested_ref"],
                name="action_pin_unique",
            ),
            models.CheckConstraint(
                condition=Q(kind__in=ACTION_PIN_KINDS)
                & Q(source_authority__in=ACTION_PIN_AUTHORITIES),
                name="valid_action_pin",
            ),
        ]


class ActionPolicy(models.Model):
    """Append-only owner approval policy version for a workflow path."""

    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    path = models.CharField(max_length=255)
    version = models.PositiveBigIntegerField()
    enabled = models.BooleanField(default=True)
    definition = models.ForeignKey(ActionDefinition, on_delete=models.PROTECT)
    approval_fingerprint = models.CharField(max_length=64)
    triggers = models.JSONField()
    runner_pools = models.JSONField()
    max_permissions = models.JSONField()
    author = models.ForeignKey(User, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["repo", "path", "version"],
                name="action_policy_version",
            ),
            models.CheckConstraint(condition=Q(version__gt=0), name="action_policy_positive_version"),
        ]
        indexes = [
            models.Index(fields=["repo", "path", "id"]),
        ]


class ActionRun(models.Model):
    """Immutable run identity unique per repository event and workflow path."""

    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    number = models.PositiveBigIntegerField()
    event_key = models.CharField(max_length=128)
    event_name = models.CharField(max_length=64)
    path = models.CharField(max_length=255)
    source_commit = models.CharField(max_length=40)
    definition = models.ForeignKey(ActionDefinition, null=True, on_delete=models.PROTECT)
    policy = models.ForeignKey(ActionPolicy, null=True, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["repo", "number"], name="action_run_number"),
            models.UniqueConstraint(
                fields=["repo", "event_key", "path"], name="action_run_event_workflow"
            ),
            models.CheckConstraint(condition=Q(number__gt=0), name="action_run_positive_number"),
        ]


class ActionAttempt(models.Model):
    """Append-only admission attempt for an ActionRun. Execution remains disabled in M1."""

    run = models.ForeignKey(ActionRun, on_delete=models.PROTECT, related_name="attempts")
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    attempt_number = models.PositiveBigIntegerField()
    admission_id = models.PositiveBigIntegerField()
    actor = models.ForeignKey(User, on_delete=models.PROTECT, related_name="action_attempts")
    # The actor of the run's first attempt, kept by reruns as `github.actor` while `actor` is the
    # writer who asked for the rerun and whose credential the attempt binds. Null: same as actor.
    event_actor = models.ForeignKey(User, null=True, on_delete=models.PROTECT, related_name="+")
    original_owner = models.ForeignKey(
        User, on_delete=models.PROTECT, related_name="owned_action_attempts"
    )
    trigger_kind = models.CharField(max_length=16)
    session_digest = models.CharField(max_length=64, null=True)
    token_id = models.PositiveBigIntegerField(null=True)
    token_digest = models.CharField(max_length=64, null=True)
    token_scope = models.CharField(max_length=7, null=True)
    token_repo_id = models.PositiveBigIntegerField(null=True)
    policy = models.ForeignKey(ActionPolicy, null=True, on_delete=models.PROTECT)
    policy_version = models.PositiveBigIntegerField(null=True)
    visibility_version = models.PositiveBigIntegerField(default=0)
    mode_version = models.PositiveBigIntegerField(default=1)
    engine_revision = models.CharField(max_length=64)
    inputs = models.JSONField()
    graph_digest = models.CharField(max_length=64, default="")
    status = models.CharField(max_length=24)
    reason = models.CharField(max_length=64)
    diagnostics = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["run", "attempt_number"], name="action_attempt_number"
            ),
            models.UniqueConstraint(
                fields=["repo", "admission_id"], name="action_attempt_admission"
            ),
            models.CheckConstraint(
                condition=Q(attempt_number__gt=0)
                & Q(admission_id__gt=0)
                & Q(status__in=ACTION_ATTEMPT_STATUSES)
                & Q(trigger_kind__in=ACTION_TRIGGER_KINDS),
                name="valid_action_attempt",
            ),
        ]
        indexes = [
            models.Index(fields=["repo", "status", "admission_id"]),
        ]


class ActionPool(models.Model):
    """Operator-enrolled Linux execution pool with explicit trust, label, and resource policy."""

    name = models.CharField(max_length=64, unique=True)
    enabled = models.BooleanField(default=False)
    tenant = models.CharField(max_length=64, default="default")
    trust_class = models.CharField(max_length=16, default="standard")
    labels = models.JSONField(default=list)
    eligible_repos = models.JSONField(default=list)
    image_digest = models.CharField(max_length=128)
    protocol_version = models.PositiveIntegerField(default=1)
    egress_policy = models.CharField(max_length=16, default="deny")
    max_concurrent_jobs = models.PositiveIntegerField(default=1)
    max_waiting_runs = models.PositiveIntegerField(default=32)
    vcpus = models.PositiveIntegerField(default=2)
    memory_mib = models.PositiveIntegerField(default=4096)
    swap_mib = models.PositiveIntegerField(default=0)
    pids_max = models.PositiveIntegerField(default=512)
    scratch_mib = models.PositiveIntegerField(default=16384)
    log_bytes_max = models.PositiveIntegerField(default=4 * 1024 * 1024)
    job_timeout_seconds = models.PositiveIntegerField(default=1800)
    run_timeout_seconds = models.PositiveIntegerField(default=7200)
    setup_timeout_seconds = models.PositiveIntegerField(default=120)
    cleanup_timeout_seconds = models.PositiveIntegerField(default=60)
    policy_revision = models.CharField(max_length=64, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(trust_class__in=ACTION_POOL_TRUST_CLASSES)
                & Q(egress_policy__in=ACTION_POOL_EGRESS_POLICIES)
                & Q(protocol_version__gt=0)
                & Q(max_concurrent_jobs__gt=0)
                & Q(max_waiting_runs__gt=0)
                & Q(vcpus__gt=0)
                & Q(memory_mib__gt=0)
                & Q(swap_mib=0)
                & Q(pids_max__gt=0)
                & Q(scratch_mib__gt=0)
                & Q(log_bytes_max__gt=0)
                & Q(job_timeout_seconds__gt=0)
                & Q(run_timeout_seconds__gte=F("job_timeout_seconds"))
                & Q(setup_timeout_seconds__gt=0)
                & Q(cleanup_timeout_seconds__gt=0),
                name="valid_action_pool",
            ),
        ]


class ActionSupervisor(models.Model):
    """Operator-enrolled supervisor identity authenticating only to supervisor channel routes."""

    pool = models.ForeignKey(ActionPool, on_delete=models.PROTECT, related_name="supervisors")
    name = models.CharField(max_length=64)
    machine_id = models.CharField(max_length=128)
    token_digest = models.CharField(max_length=64, unique=True)
    enabled = models.BooleanField(default=True)
    protocol_version = models.PositiveIntegerField(default=1)
    revoked_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["pool", "name"], name="action_supervisor_name"),
            models.CheckConstraint(
                condition=Q(protocol_version__gt=0),
                name="valid_action_supervisor",
            ),
        ]


class ActionJob(models.Model):
    """Authorized job unit inside an ActionAttempt with immutable plan, pool policy, and terminal publication."""

    attempt = models.ForeignKey(ActionAttempt, on_delete=models.PROTECT, related_name="jobs")
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    pool = models.ForeignKey(ActionPool, on_delete=models.PROTECT)
    pool_policy_revision = models.CharField(max_length=64)
    call_path = models.CharField(max_length=255, default=".")
    job_id = models.CharField(max_length=128)
    matrix_key = models.CharField(max_length=128, default="")
    # A partial rerun copies a kept job's finished row from the previous attempt; it is inserted
    # terminal, never claimed, and its steps and logs stay on the row it was copied from.
    reused_from = models.ForeignKey("self", null=True, on_delete=models.PROTECT, related_name="+")
    runner_label = models.CharField(max_length=64)
    job_digest = models.CharField(max_length=64)
    plan = models.JSONField()
    status = models.CharField(max_length=24, default="waiting")
    conclusion = models.CharField(max_length=16, default="")
    reason = models.CharField(max_length=64, default="queued")
    cancel_requested = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True)
    finished_at = models.DateTimeField(null=True)
    published_at = models.DateTimeField(null=True)
    log_expires_at = models.DateTimeField(null=True, db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["attempt", "call_path", "job_id", "matrix_key"],
                name="action_job_identity",
            ),
            models.CheckConstraint(
                condition=Q(status__in=ACTION_JOB_STATUSES)
                & Q(conclusion__in=ACTION_JOB_CONCLUSIONS),
                name="valid_action_job",
            ),
        ]
        indexes = [
            models.Index(fields=["pool", "status", "runner_label", "id"]),
            models.Index(fields=["repo", "status", "id"]),
        ]


class JobAttempt(models.Model):
    """One leased supervisor claim generation with a single-use launch permit and cleanup proof."""

    job = models.ForeignKey(ActionJob, on_delete=models.PROTECT, related_name="claims")
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    pool = models.ForeignKey(ActionPool, on_delete=models.PROTECT)
    supervisor = models.ForeignKey(ActionSupervisor, on_delete=models.PROTECT)
    generation = models.PositiveBigIntegerField()
    claim_id = models.CharField(max_length=32, unique=True)
    job_digest = models.CharField(max_length=64)
    machine_id = models.CharField(max_length=128)
    scope_id = models.CharField(max_length=128)
    permit_id = models.CharField(max_length=32, null=True, unique=True)
    permit_message_id = models.CharField(max_length=64, null=True)
    permit_issued_at = models.DateTimeField(null=True)
    permit_consumed_at = models.DateTimeField(null=True)
    heartbeat_at = models.DateTimeField()
    lease_expires_at = models.DateTimeField(db_index=True)
    job_deadline_at = models.DateTimeField(null=True)
    status = models.CharField(max_length=24, default="leased")
    reason = models.CharField(max_length=64, default="leased")
    cleanup_verified = models.BooleanField(default=False)
    cleanup_proof = models.JSONField(default=dict)
    last_sequence = models.PositiveBigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["job", "generation"], name="job_attempt_generation"),
            models.UniqueConstraint(
                fields=["job"],
                condition=Q(
                    status__in=("leased", "running", "cleaning", "cancelling", "recovery_required")
                ),
                name="one_active_job_claim",
            ),
            models.CheckConstraint(
                condition=Q(generation__gt=0) & Q(status__in=ACTION_CLAIM_STATUSES),
                name="valid_job_attempt",
            ),
        ]
        indexes = [
            models.Index(fields=["pool", "status", "lease_expires_at"]),
        ]


class ActionAttemptGraph(models.Model):
    """Immutable job graph of one ActionAttempt: per-job templates and the control-plane contexts.

    Job rows are created from these templates as their `needs` settle, so a rerun or a later
    advance never re-reads the workflow. `cancel_requested_at` is the run-level cancel marker that
    `cancelled()` reads; it can only be set once.
    """

    attempt = models.OneToOneField(ActionAttempt, on_delete=models.PROTECT, related_name="graph")
    templates = models.JSONField()
    contexts = models.JSONField()
    max_jobs = models.PositiveIntegerField()
    cancel_requested_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(max_jobs__gt=0), name="valid_action_attempt_graph"),
        ]


class ActionJobOutput(models.Model):
    """Append-only job outputs, recorded once when the job reaches a terminal state."""

    job = models.OneToOneField(ActionJob, on_delete=models.PROTECT, related_name="output")
    outputs = models.JSONField()
    dropped = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)


class ActionCallInstance(models.Model):
    """The decision for one reusable workflow call in an attempt's graph, recorded once.

    `call_path` is the call's graph key (`build`, or `build/inner` when nested). A call that runs
    stores its evaluated, typed `inputs`, which every job it calls reads as `inputs`; a call that
    does not run (its `if:` was false, its needs failed, or its inputs were invalid) has its jobs
    materialized as finished in the same transaction. Rows are append-only.
    """

    attempt = models.ForeignKey(ActionAttempt, on_delete=models.PROTECT, related_name="call_instances")
    call_path = models.CharField(max_length=128)
    run = models.BooleanField()
    inputs = models.JSONField(default=dict)
    reason = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["attempt", "call_path"], name="action_call_instance_identity"),
        ]


class ActionConcurrency(models.Model):
    """One run's or one job's place in a repository concurrency group.

    `job` is null for a workflow-level slot. At most one slot per (repo, group) holds the group;
    the others wait in creation order. A slot moves pending → holding → released, or ends
    cancelled while pending; it is released only once its owner is terminal (after cleanup).
    `group_key` is the SHA-256 of the case-folded group, since groups compare case-insensitively.
    """

    STATUSES = ("pending", "holding", "released", "cancelled")
    QUEUES = ("single", "max")

    repo = models.ForeignKey(Repository, on_delete=models.CASCADE, related_name="action_concurrency")
    group_key = models.CharField(max_length=64)
    group = models.CharField(max_length=400)
    attempt = models.ForeignKey(ActionAttempt, on_delete=models.PROTECT, related_name="concurrency_slots")
    job = models.ForeignKey(
        ActionJob, null=True, on_delete=models.PROTECT, related_name="concurrency_slots"
    )
    queue = models.CharField(max_length=8, default="single")
    cancel_in_progress = models.BooleanField(default=False)
    status = models.CharField(max_length=16)
    reason = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    acquired_at = models.DateTimeField(null=True)
    finished_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["repo", "group_key"],
                condition=Q(status="holding"),
                name="one_action_concurrency_holder",
            ),
            models.UniqueConstraint(
                fields=["attempt"],
                condition=Q(job__isnull=True),
                name="one_action_workflow_concurrency",
            ),
            models.UniqueConstraint(
                fields=["job"],
                condition=Q(job__isnull=False),
                name="one_action_job_concurrency",
            ),
            models.CheckConstraint(
                condition=Q(status__in=("pending", "holding", "released", "cancelled"))
                & Q(queue__in=("single", "max"))
                & ~(Q(cancel_in_progress=True) & Q(queue="max"))
                & (Q(status="pending") | Q(status="cancelled") | Q(acquired_at__isnull=False))
                & (Q(status__in=("pending", "holding")) | Q(finished_at__isnull=False)),
                name="valid_action_concurrency",
            ),
        ]
        indexes = [models.Index(fields=["repo", "group_key", "status", "id"])]


ACTION_ENVIRONMENT_BRANCH_POLICIES = ("all", "protected", "selected")
ACTION_ENVIRONMENT_GATE_STATUSES = ("pending", "approved", "rejected", "expired", "invalidated")


class ActionEnvironment(models.Model):
    """Protection rules jobs naming this environment must pass before a runner takes them.

    `key` is the lower-cased name, since GitHub compares environment names case-insensitively.
    `reviewers` holds user IDs, any one of whom may approve; an empty list needs no approval.
    `patterns` holds `branch:<pattern>` and `tag:<pattern>` lines for the selected branch policy.
    The version comes from the repository's settings clock, like a variable's."""

    repo = models.ForeignKey(Repository, on_delete=models.PROTECT, related_name="+")
    name = models.CharField(max_length=255)
    key = models.CharField(max_length=255)
    version = models.PositiveBigIntegerField()
    reviewers = models.JSONField()
    wait_minutes = models.PositiveIntegerField()
    branch_policy = models.CharField(max_length=16)
    patterns = models.JSONField()
    # The operator destination (GIT_PLATFORM_DESTINATIONS) that receives this environment's
    # deployment requests, with the generation and revision it had when an administrator chose it.
    # All three are set together or all empty; empty means deployments are only recorded.
    receiver = models.CharField(max_length=64, null=True, default=None)
    receiver_generation = models.PositiveIntegerField(null=True, default=None)
    receiver_revision = models.CharField(max_length=64, null=True, default=None)
    updated_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["repo", "key"], name="action_environment_key"),
            models.CheckConstraint(
                condition=Q(version__gte=1)
                & Q(wait_minutes__lte=43200)
                & Q(branch_policy__in=ACTION_ENVIRONMENT_BRANCH_POLICIES),
                name="valid_action_environment",
            ),
        ]


class ActionEnvironmentGate(models.Model):
    """One job's wait for its environment, bound to the environment revision it was admitted
    under. `environment_pk` is not a foreign key: deleting the environment must leave the gate,
    which then no longer matches any row and fails its job. A decision is recorded on the gate,
    since one approval or rejection settles it."""

    job = models.OneToOneField(ActionJob, on_delete=models.PROTECT, related_name="environment_gate")
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT, related_name="+")
    environment_pk = models.PositiveBigIntegerField()
    environment_name = models.CharField(max_length=255)
    revision = models.PositiveBigIntegerField()
    needs_review = models.BooleanField()
    release_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    digest = models.CharField(max_length=64)
    status = models.CharField(max_length=16)
    decided_by = models.ForeignKey(User, null=True, on_delete=models.PROTECT, related_name="+")
    decided_at = models.DateTimeField(null=True)
    comment = models.TextField(default="")
    created_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(status__in=ACTION_ENVIRONMENT_GATE_STATUSES), name="valid_action_environment_gate"
            ),
        ]
        indexes = [models.Index(fields=["status", "expires_at"])]


ACTION_ENVIRONMENT_VARIABLES = 100
ACTION_ENVIRONMENT_VARIABLE_BYTES = 256 * 1024


class ActionEnvironmentVariable(models.Model):
    """One environment variable for the `vars` context of jobs that name the environment. Names
    and values follow the repository-variable rules. A variable has no version of its own: SQL
    triggers advance the environment's version on every insert, update and delete, so an approval
    bound to that version also covers the values."""

    environment = models.ForeignKey(ActionEnvironment, on_delete=models.CASCADE, related_name="variables")
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT, related_name="+")
    name = models.CharField(max_length=ACTION_VARIABLE_NAME_LENGTH)
    value = models.TextField()
    updated_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["environment", "name"], name="action_environment_variable_name"),
        ]


class ActionEnvironmentSecret(models.Model):
    """One environment secret, encrypted like a repository secret. Its version is the environment
    version its last value write produced: SQL triggers advance the environment's version on every
    value write and delete, but not on a key rotation, which keeps the version."""

    environment = models.ForeignKey(ActionEnvironment, on_delete=models.CASCADE, related_name="secrets")
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT, related_name="+")
    name = models.CharField(max_length=ACTION_VARIABLE_NAME_LENGTH)
    version = models.PositiveBigIntegerField()
    key_id = models.CharField(max_length=ACTION_SECRET_KEY_ID_LENGTH)
    nonce = models.BinaryField(max_length=ACTION_SECRET_NONCE_BYTES)
    ciphertext = models.BinaryField(max_length=ACTION_VARIABLE_VALUE_BYTES + ACTION_SECRET_TAG_BYTES)
    updated_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["environment", "name"], name="action_environment_secret_name"),
            models.CheckConstraint(condition=Q(version__gte=1), name="action_environment_secret_version"),
        ]


class ActionEnvironmentSnapshot(models.Model):
    """The variables of one environment revision, written once when the first gate at that
    revision opens. Gates name the revision, so a job reads the values its approval covered even
    after the environment changes or is deleted."""

    repo = models.ForeignKey(Repository, on_delete=models.PROTECT, related_name="+")
    environment_pk = models.PositiveBigIntegerField()
    revision = models.PositiveBigIntegerField()
    variables = models.JSONField(default=dict)
    # The environment's receiver at this revision, so a job reports to the receiver its approval
    # covered even if the environment changes while it runs.
    receiver = models.CharField(max_length=64, null=True, default=None)
    receiver_generation = models.PositiveIntegerField(null=True, default=None)
    receiver_revision = models.CharField(max_length=64, null=True, default=None)
    created_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["environment_pk", "revision"], name="action_environment_snapshot"),
        ]


ACTION_DEPLOYMENT_URL_CHARS = 512


class ActionDeployment(models.Model):
    """The deployment one gated job records, written with its gate unless the job sets
    `deployment: false`. Every field but the URL is copied from the gate, job and run and never
    changes; the URL the job reports is set once before the job finishes. The status history is
    derived from the gate, the job and its claims, plus statuses the job posts itself."""

    repo = models.ForeignKey(Repository, on_delete=models.PROTECT, related_name="+")
    job = models.OneToOneField(ActionJob, on_delete=models.PROTECT, related_name="deployment")
    gate = models.OneToOneField(ActionEnvironmentGate, on_delete=models.PROTECT, related_name="deployment")
    environment_pk = models.PositiveBigIntegerField()
    environment_name = models.CharField(max_length=255)
    environment_key = models.CharField(max_length=255)
    revision = models.PositiveBigIntegerField()
    digest = models.CharField(max_length=64)
    sha = models.CharField(max_length=40)
    ref = models.CharField(max_length=255)
    actor = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    url = models.CharField(max_length=ACTION_DEPLOYMENT_URL_CHARS, default="")
    created_at = models.DateTimeField()

    class Meta:
        indexes = [models.Index(fields=["repo", "environment_key", "id"])]


ACTION_DEPLOYMENT_REQUEST_STATES = ("pending", "sending", "accepted", "rejected", "unresolved", "stopped")
# Requests in these states hold later jobs naming the same environment: the receiver has not
# answered yet, or may have acted without the platform knowing.
ACTION_DEPLOYMENT_REQUEST_HOLDING = ("pending", "sending", "unresolved")
ACTION_DEPLOYMENT_ATTEMPT_OUTCOMES = (
    "sending",
    "accepted",
    "rejected",
    "uncertain",
    "timeout",
    "transport",
    "interrupted",
)
ACTION_DEPLOYMENT_ATTEMPTS = 4
# What the receiver's signed ledger GET answered about an unresolved attempt (M7f2): 200 with
# `accepted` or `rejected`, 404 for a request it never recorded, a 200 without a readable state,
# another status, or no answer at all.
ACTION_DEPLOYMENT_CHECK_OUTCOMES = ("accepted", "rejected", "absent", "invalid", "uncertain", "timeout", "transport")
ACTION_DEPLOYMENT_RESOLUTIONS = ("accepted", "rejected")


class ActionDeploymentRequest(models.Model):
    """The intent to tell an environment's receiver about one successful deployment.

    Written in the transaction that records the job's success, with the destination's name,
    generation and revision from the environment revision the job ran under and a body fixed at
    that moment. Only attempt rows move the state (SQL triggers in migrations 0048 and 0049):
    sending, its result, a receiver check that settles an unresolved request, and a resend after
    the receiver answered that it never recorded it. `stopped` ends a request whose authority or
    target lapsed before it was sent, or after the receiver confirmed it never recorded it. After
    the last attempt only an `ActionDeploymentResolution` settles a request the receiver did not.
    """

    repo = models.ForeignKey(Repository, on_delete=models.PROTECT, related_name="+")
    deployment = models.OneToOneField(ActionDeployment, on_delete=models.PROTECT, related_name="request")
    environment_pk = models.PositiveBigIntegerField()
    environment_key = models.CharField(max_length=255)
    destination = models.CharField(max_length=64)
    destination_generation = models.PositiveIntegerField()
    destination_revision = models.CharField(max_length=64)
    body = models.TextField()
    state = models.CharField(max_length=16, default="pending")
    attempt_count = models.PositiveSmallIntegerField(default=0)
    reason = models.CharField(max_length=64, default="")
    created_at = models.DateTimeField()
    resolved_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(state__in=ACTION_DEPLOYMENT_REQUEST_STATES)
                & Q(attempt_count__lte=ACTION_DEPLOYMENT_ATTEMPTS),
                name="valid_action_deployment_request",
            ),
        ]
        indexes = [models.Index(fields=["repo", "environment_key", "state", "id"])]


class ActionDeploymentAttempt(models.Model):
    """One transmission of a deployment request, written before the request is sent.

    The check fields record the receiver's latest answer to the signed ledger GET about this
    attempt while it is the request's last and unresolved; `checks` counts the queries. Only the
    latest answer is kept, so an unresolved request cannot grow without bound."""

    request = models.ForeignKey(ActionDeploymentRequest, on_delete=models.PROTECT, related_name="attempts")
    number = models.PositiveSmallIntegerField()
    started_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True)
    outcome = models.CharField(max_length=12, default="sending")
    http_status = models.PositiveSmallIntegerField(null=True)
    checks = models.PositiveIntegerField(default=0)
    checked_at = models.DateTimeField(null=True)
    check_outcome = models.CharField(max_length=12, default="")
    check_status = models.PositiveSmallIntegerField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["request", "number"], name="one_action_deployment_attempt"),
            models.CheckConstraint(
                condition=Q(number__range=(1, ACTION_DEPLOYMENT_ATTEMPTS))
                & Q(outcome__in=ACTION_DEPLOYMENT_ATTEMPT_OUTCOMES),
                name="valid_action_deployment_attempt",
            ),
        ]


class ActionDeploymentResolution(models.Model):
    """An administrator's audited decision on a request still unresolved after its last attempt.
    Written once and never changed; a SQL trigger (migration 0049) settles the request with it."""

    request = models.OneToOneField(ActionDeploymentRequest, on_delete=models.PROTECT, related_name="resolution")
    state = models.CharField(max_length=16)
    comment = models.CharField(max_length=1000)
    actor = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField()


class ActionStep(models.Model):
    """Observed step lifecycle inside a JobAttempt, separating outcome from conclusion."""

    job = models.ForeignKey(ActionJob, on_delete=models.PROTECT, related_name="steps")
    claim = models.ForeignKey(JobAttempt, on_delete=models.PROTECT, related_name="steps")
    ordinal = models.PositiveIntegerField()
    phase = models.CharField(max_length=16, default="main")
    step_id = models.CharField(max_length=64, default="")
    name = models.CharField(max_length=200)
    expected = models.BooleanField(default=True)
    status = models.CharField(max_length=16, default="pending")
    outcome = models.CharField(max_length=16, default="")
    conclusion = models.CharField(max_length=16, default="")
    exit_code = models.IntegerField(null=True)
    signal_num = models.IntegerField(null=True)
    outputs = models.JSONField(default=dict)
    started_at = models.DateTimeField(null=True)
    finished_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["claim", "phase", "ordinal"], name="action_step_ordinal"
            ),
            models.CheckConstraint(
                condition=Q(ordinal__gt=0)
                & Q(phase__in=ACTION_STEP_PHASES)
                & Q(status__in=ACTION_STEP_STATUSES),
                name="valid_action_step",
            ),
        ]


class ActionObservation(models.Model):
    """Append-only authenticated supervisor observation frame for deduplication and audit."""

    claim = models.ForeignKey(JobAttempt, on_delete=models.PROTECT, related_name="observations")
    sequence = models.PositiveBigIntegerField()
    message_id = models.CharField(max_length=64)
    kind = models.CharField(max_length=24)
    payload_digest = models.CharField(max_length=64)
    payload = models.JSONField()
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["claim", "sequence"], name="action_observation_sequence"
            ),
            models.CheckConstraint(
                condition=Q(sequence__gt=0) & Q(kind__in=ACTION_OBSERVATION_KINDS),
                name="valid_action_observation",
            ),
        ]


class ActionLogChunk(models.Model):
    """Ordered sanitized step/phase log chunks published only after cleanup and final checks."""

    job = models.ForeignKey(ActionJob, on_delete=models.PROTECT, related_name="log_chunks")
    claim = models.ForeignKey(JobAttempt, on_delete=models.PROTECT, related_name="log_chunks")
    phase = models.CharField(max_length=16, default="main")
    step_ordinal = models.PositiveIntegerField(default=0)
    seq = models.PositiveBigIntegerField()
    line_start = models.PositiveBigIntegerField(default=1)
    line_count = models.PositiveBigIntegerField(default=0)
    content = models.TextField()
    byte_length = models.PositiveIntegerField(default=0)
    truncated = models.BooleanField(default=False)
    published = models.BooleanField(default=False)
    expires_at = models.DateTimeField(null=True, db_index=True)
    purged = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["claim", "seq"], name="action_log_chunk_sequence"
            ),
            models.CheckConstraint(
                condition=Q(seq__gt=0) & Q(phase__in=ACTION_STEP_PHASES),
                name="valid_action_log_chunk",
            ),
        ]
        indexes = [
            models.Index(fields=["job", "published", "seq"]),
        ]


class ActionQuarantine(models.Model):
    """Quarantined machine/scope identity blocking reuse until verified teardown."""

    pool = models.ForeignKey(ActionPool, on_delete=models.PROTECT)
    supervisor = models.ForeignKey(ActionSupervisor, on_delete=models.PROTECT)
    claim = models.ForeignKey(JobAttempt, null=True, on_delete=models.PROTECT)
    machine_id = models.CharField(max_length=128)
    scope_id = models.CharField(max_length=128)
    reason = models.CharField(max_length=128)
    resolved_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["pool", "machine_id", "resolved_at"]),
            models.Index(fields=["pool", "scope_id", "resolved_at"]),
        ]


ACTION_EVENT_NAMES = (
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
ACTION_EVENT_STATUSES = ("pending", "processed", "gap", "suppressed")
ACTION_PENDING_ORIGINS = ("http_receive", "mirror_pull", "hybrid_direct", "hybrid_publish")


class ActionPendingReceive(models.Model):
    """Pre-receive ref baseline captured before Git mutation so M3 never fabricates pushes."""

    repo = models.OneToOneField(Repository, primary_key=True, on_delete=models.PROTECT)
    operation_id = models.CharField(max_length=64)
    origin = models.CharField(max_length=24, default="http_receive")
    actor = models.ForeignKey(User, null=True, on_delete=models.PROTECT, related_name="+")
    ref_baseline = models.JSONField(null=True)
    default_branch = models.CharField(max_length=255, default="")
    started = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(origin__in=ACTION_PENDING_ORIGINS),
                name="valid_action_pending_origin",
            ),
        ]


class ActionEvent(models.Model):
    """Durable, deduplicated Git or SQL-native event record for Actions scheduling (M3)."""

    repo = models.ForeignKey(Repository, on_delete=models.PROTECT, related_name="action_events")
    origin_op = models.CharField(max_length=96)
    occurrence = models.PositiveIntegerField(default=0)
    event_name = models.CharField(max_length=48)
    action = models.CharField(max_length=32, default="")
    actor = models.ForeignKey(User, null=True, on_delete=models.PROTECT, related_name="+")
    occurred_at = models.DateTimeField()
    visibility_version = models.PositiveBigIntegerField(default=0)
    mode_version = models.PositiveBigIntegerField(default=0)
    payload_schema = models.CharField(max_length=32, default="v1")
    payload = models.JSONField(default=dict)
    ref = models.CharField(max_length=255, default="")
    before_oid = models.CharField(max_length=40, default="")
    after_oid = models.CharField(max_length=40, default="")
    peeled_commit = models.CharField(max_length=40, default="")
    forced = models.BooleanField(default=False)
    pull_number = models.PositiveIntegerField(null=True)
    pull_generation = models.PositiveIntegerField(null=True)
    head_oid = models.CharField(max_length=40, default="")
    base_oid = models.CharField(max_length=40, default="")
    is_gap = models.BooleanField(default=False)
    origin_run_id = models.PositiveBigIntegerField(null=True)
    status = models.CharField(max_length=20, default="pending")
    processed_at = models.DateTimeField(null=True)
    diagnostics = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["repo", "origin_op", "occurrence"],
                name="action_event_unique_occurrence",
            ),
            models.CheckConstraint(
                condition=Q(event_name__in=ACTION_EVENT_NAMES) & Q(status__in=ACTION_EVENT_STATUSES),
                name="valid_action_event",
            ),
        ]
        indexes = [
            models.Index(fields=["status", "repo", "id"]),
            models.Index(fields=["repo", "event_name", "id"]),
        ]


class ActionSourcePin(models.Model):
    """Quota-bound private Git object pin retaining exact event commits until consumers close."""

    repo = models.ForeignKey(Repository, on_delete=models.PROTECT, related_name="action_source_pins")
    event = models.ForeignKey(
        ActionEvent, null=True, on_delete=models.PROTECT, related_name="source_pins"
    )
    ref = models.CharField(max_length=255)
    commit_oid = models.CharField(max_length=40)
    base_oid = models.CharField(max_length=40, default="")
    head_oid = models.CharField(max_length=40, default="")
    tree_oid = models.CharField(max_length=40, default="")
    pin_ref = models.CharField(max_length=255, default="")
    byte_length = models.PositiveBigIntegerField(default=0)
    expires_at = models.DateTimeField(null=True, db_index=True)
    purged = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["repo", "purged", "expires_at"]),
            models.Index(fields=["repo", "commit_oid"]),
        ]


MERGE_CANDIDATE_STATUSES = ("testing", "used", "invalidated")


class MergeCandidate(models.Model):
    """The one commit a queued merge attempt tests with `merge_group` and publishes if it passes.

    Built once at the front of the target's queue and kept under `refs/git-platform/queue/<attempt>`
    while under test. `used` means the attempt published this exact commit; `invalidated` means the
    attempt ended first. Never rebuilt, because preparation stamps a new commit time.
    """

    attempt = models.OneToOneField(
        MergeAttempt, primary_key=True, on_delete=models.PROTECT, related_name="candidate"
    )
    repo = models.ForeignKey(Repository, on_delete=models.PROTECT, related_name="+")
    base_oid = models.CharField(max_length=40)
    head_oid = models.CharField(max_length=40)
    tree_oid = models.CharField(max_length=40)
    candidate_oid = models.CharField(max_length=40)
    logical_ref = models.CharField(max_length=255)
    rule_version = models.PositiveBigIntegerField()
    event = models.OneToOneField(ActionEvent, on_delete=models.PROTECT, related_name="+")
    status = models.CharField(max_length=12, default="testing")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(status__in=MERGE_CANDIDATE_STATUSES), name="merge_candidate_status"
            ),
        ]


class ActionForkApproval(models.Model):
    """A member's approval to run Actions once for one published fork revision.

    Fork pull request events never run on their own. Each approval captures one `pull_request`
    event with origin `fork_approval:<id>`, and only such an event, for the revision that is still
    current, runs, as an untrusted run on isolated pools. A new revision needs a new approval.
    """

    repo = models.ForeignKey(Repository, on_delete=models.PROTECT, related_name="+")
    pull = models.ForeignKey(Pull, on_delete=models.PROTECT, related_name="+")
    revision = models.ForeignKey(ProposalRevision, on_delete=models.PROTECT, related_name="+")
    approver = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)


class ActionEventCursor(models.Model):
    """Durable per-repository event processing cursor and unresolved discovery-gap marker."""

    repo = models.OneToOneField(Repository, primary_key=True, on_delete=models.PROTECT)
    last_event_id = models.PositiveBigIntegerField(default=0)
    unresolved_gap = models.BooleanField(default=False)
    gap_event = models.ForeignKey(
        ActionEvent, null=True, on_delete=models.PROTECT, related_name="+"
    )
    updated_at = models.DateTimeField(auto_now=True)


class ActionScheduleEntry(models.Model):
    """Validated five-field cron schedule entry bound to an enabled ActionPolicy."""

    repo = models.ForeignKey(Repository, on_delete=models.PROTECT, related_name="action_schedules")
    policy = models.ForeignKey(ActionPolicy, on_delete=models.PROTECT, related_name="schedules")
    entry_index = models.PositiveIntegerField()
    cron_expr = models.CharField(max_length=128)
    timezone_name = models.CharField(max_length=64, default="UTC")
    last_due_utc = models.DateTimeField(null=True)
    next_due_utc = models.DateTimeField(null=True, db_index=True)
    skipped_slots = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["policy", "entry_index"], name="action_schedule_entry_unique"
            ),
        ]


class ActionScheduleRun(models.Model):
    """Unique UTC schedule occurrence ledger preventing duplicate fires across competing timers."""

    repo = models.ForeignKey(Repository, on_delete=models.PROTECT)
    policy = models.ForeignKey(ActionPolicy, on_delete=models.PROTECT)
    entry_index = models.PositiveIntegerField()
    scheduled_utc = models.DateTimeField()
    event = models.ForeignKey(ActionEvent, null=True, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["policy", "entry_index", "scheduled_utc"],
                name="action_schedule_run_unique_slot",
            ),
        ]


ACTION_BUNDLE_REF_KINDS = ("commit", "tag", "branch")
ACTION_BUNDLE_RUNTIMES = ("node20", "node24", "composite", "docker")
ACTION_GRANT_KINDS = ("api_git", "transfer", "oidc", "runtime")
ACTION_DEPLOYMENT_STATES = (
    "error",
    "failure",
    "inactive",
    "in_progress",
    "queued",
    "pending",
    "success",
)
ACTION_COMPAT_SURFACES = ("rest", "graphql", "git", "runtime", "egress")


class ActionBundle(models.Model):
    """Reviewed immutable local/mirrored action bundle pinned by commit and content SHA-256 (M4)."""

    repository = models.CharField(max_length=128)
    subpath = models.CharField(max_length=255, default="")
    requested_ref = models.CharField(max_length=128)
    ref_kind = models.CharField(max_length=16, default="commit")
    resolved_commit = models.CharField(max_length=40)
    content_sha256 = models.CharField(max_length=64, db_index=True)
    runtime = models.CharField(max_length=16, default="node20")
    license_name = models.CharField(max_length=64, default="MIT")
    archive_bytes = models.BinaryField()
    approved = models.BooleanField(default=True)
    reviewed_by = models.ForeignKey(User, null=True, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["repository", "subpath", "requested_ref", "ref_kind"],
                name="action_bundle_ref_unique",
            ),
            models.CheckConstraint(
                condition=Q(ref_kind__in=ACTION_BUNDLE_REF_KINDS)
                & Q(runtime__in=ACTION_BUNDLE_RUNTIMES),
                name="valid_action_bundle",
            ),
        ]
        indexes = [
            models.Index(fields=["repository", "subpath", "requested_ref"]),
        ]


class ActionGrant(models.Model):
    """Short-lived job-scoped credential strictly isolated from native session and bearer tokens (M4)."""

    repo = models.ForeignKey(Repository, on_delete=models.PROTECT, related_name="action_grants")
    job = models.ForeignKey(ActionJob, on_delete=models.PROTECT, related_name="grants")
    claim = models.ForeignKey(JobAttempt, on_delete=models.PROTECT, related_name="grants")
    kind = models.CharField(max_length=16)
    token_digest = models.CharField(max_length=64, unique=True)
    scopes = models.JSONField(default=dict)
    audience = models.CharField(max_length=128, default="local-compat")
    authority_version = models.PositiveBigIntegerField(default=1)
    generation = models.PositiveBigIntegerField()
    expires_at = models.DateTimeField(db_index=True)
    revoked_at = models.DateTimeField(null=True)
    revoke_reason = models.CharField(max_length=64, default="")
    request_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(kind__in=ACTION_GRANT_KINDS) & Q(generation__gt=0),
                name="valid_action_grant",
            ),
        ]
        indexes = [
            models.Index(fields=["claim", "kind", "revoked_at"]),
            models.Index(fields=["job", "revoked_at"]),
        ]


class ActionDeploymentStatus(models.Model):
    """Deployment status entries written through the scoped Actions compatibility API (M4/M7)."""

    repo = models.ForeignKey(
        Repository, on_delete=models.PROTECT, related_name="action_deployment_statuses"
    )
    deployment_id = models.PositiveBigIntegerField()
    run = models.ForeignKey(ActionRun, null=True, on_delete=models.PROTECT)
    job = models.ForeignKey(ActionJob, null=True, on_delete=models.PROTECT)
    environment = models.CharField(max_length=128, default="default")
    state = models.CharField(max_length=16)
    description = models.CharField(max_length=255, default="")
    target_url = models.CharField(max_length=512, default="")
    creator = models.ForeignKey(User, null=True, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(state__in=ACTION_DEPLOYMENT_STATES) & Q(deployment_id__gt=0),
                name="valid_action_deployment_status",
            ),
        ]
        indexes = [
            models.Index(fields=["repo", "deployment_id", "id"]),
        ]


class ActionCompatFailure(models.Model):
    """Durable record of unsupported or denied compatibility API/GraphQL/Git calls per job claim."""

    repo = models.ForeignKey(Repository, on_delete=models.PROTECT, related_name="+")
    job = models.ForeignKey(ActionJob, on_delete=models.PROTECT, related_name="compat_failures")
    claim = models.ForeignKey(JobAttempt, on_delete=models.PROTECT, related_name="compat_failures")
    surface = models.CharField(max_length=16)
    method = models.CharField(max_length=16, default="")
    path = models.CharField(max_length=255, default="")
    code = models.CharField(max_length=64)
    detail = models.CharField(max_length=512, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(surface__in=ACTION_COMPAT_SURFACES),
                name="valid_action_compat_failure",
            ),
        ]


class ActionSourceApproval(models.Model):
    """A source owner's offer bound to an immutable consumer policy revision."""

    source_repo = models.ForeignKey(Repository, on_delete=models.PROTECT, related_name="+")
    consumer_repo = models.ForeignKey(Repository, on_delete=models.PROTECT, related_name="+")
    source_owner = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    consumer_owner = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    source_visibility_version = models.PositiveBigIntegerField()
    consumer_visibility_version = models.PositiveBigIntegerField()
    source_mode_version = models.PositiveBigIntegerField()
    consumer_mode_version = models.PositiveBigIntegerField()
    source_commit = models.CharField(max_length=40)
    policy = models.ForeignKey(ActionPolicy, on_delete=models.PROTECT)
    offered_at = models.DateTimeField(auto_now_add=True)
    accepted_at = models.DateTimeField(null=True)
    revoked_at = models.DateTimeField(null=True)
    revoked_by = models.ForeignKey(User, null=True, on_delete=models.PROTECT, related_name="+")
    revoked_from = models.ForeignKey(
        Repository, null=True, on_delete=models.PROTECT, related_name="+"
    )
