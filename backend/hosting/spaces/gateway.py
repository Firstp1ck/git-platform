"""Single-command smart HTTP admission. Staging is never a fetch destination."""

import base64
import re
import time

from django.db import DatabaseError, transaction

from .. import merges
from ..access import auth_required, authorized, digest, forbidden, invalid_credentials
from ..errors import Limit, Problem, Unavailable, invalid
from ..git import HTTP_TIMEOUT, budget, checked_mode, git, repository_path
from ..models import SpaceToken
from ..publication import locked
from . import access, journal, policy, storage

ZERO = "0" * 40


def private(request, pk, name, write):
    header = request.headers.get("Authorization")
    if header is None:
        raise auth_required()
    scheme, _, data = header.partition(" ")
    try:
        user, secret = base64.b64decode(data, validate=True).decode("ascii").split(":", 1)
    except ValueError:
        raise invalid_credentials() from None
    if scheme.lower() != "basic" or not re.fullmatch("spc_[A-Za-z0-9_-]{43}", secret):
        raise invalid_credentials()
    token = (
        SpaceToken.objects.select_related("user", "space__repo__mode_record")
        .filter(
            space__repo_id=pk,
            space_id=name,
            user__username=user,
            user__is_active=True,
            digest=digest(secret),
            revoked=False,
            space__sealed=False,
            space__repo__ready=True,
        )
        .first()
    )
    if not token:
        raise invalid_credentials()
    space = token.space
    if checked_mode(space.repo).mode != "hybrid":
        raise invalid_credentials()
    access.require(space, token.user, "contributor" if write else "viewer")
    if write and (token.scope != "write" or token.version != space.version):
        raise forbidden()
    return token


def direct(actor, repo, branch=None):
    writer = access.writer(repo, actor.user)
    mode = repo.mode_record
    if (
        not writer
        or writer.acknowledged != mode.version
        or not mode.branches
        or not mode.paths
        or (
            branch
            and (
                branch not in mode.branches
                or repo.mergepolicy_set.filter(branch=branch, protected=True).exists()
            )
        )
    ):
        raise forbidden()


def command(body):
    if not re.fullmatch(rb"[a-f0-9A-F]{4}", body[:4]):
        raise invalid()
    size = int(body[:4], 16)
    row = body[4:size].partition(b"\0")[0].rstrip(b"\n")
    command = re.fullmatch(rb"([0-9a-f]{40}) ([0-9a-f]{40}) refs/heads/([a-zA-Z0-9._+/-]+)", row)
    if not command or body[size : size + 4] != b"0000":
        raise invalid("Push exactly one branch.")
    old, new, branch = [field.decode("ascii") for field in command.groups()]
    if new in (ZERO, old):
        raise forbidden()
    return None if old == ZERO else old, new, policy.branch(branch)


def inspect(path, before, branch, old, new, paths):
    ref = "refs/heads/" + branch
    if (
        storage.refs(path) != {**before, ref: new}
        or storage.run(path, "cat-file", "-t", new) != b"commit\n"
    ):
        raise forbidden()
    if old and storage.run(path, "merge-base", "--is-ancestor", old, new, missing_ok=True) is None:
        raise forbidden()
    if old and paths is not None:
        # A fast-forward can introduce changes already reachable on another
        # public ref. Those commits are excluded from the new-ancestry walk.
        delta = policy.changed(policy.tree(path, old), policy.tree(path, new))
        if any(not policy.matches(key, paths) for key in delta):
            raise forbidden()
    tips = set(before.values())
    revisions = "".join(f"^{value}\n" for value in tips)
    rows = (
        storage.run(
            path,
            "rev-list",
            "--parents",
            "--max-count=257",
            "--stdin",
            body=(new + "\n" + revisions).encode(),
        )
        .decode("ascii")
        .splitlines()
    )
    if len(rows) > 256:
        raise Limit()
    commits = []
    for row in rows:
        item, *parents = row.split()
        if len(parents) > 1:
            raise forbidden()
        entries = policy.tree(path, item)
        if paths is not None:
            previous = policy.tree(path, parents[0]) if parents else {}
            if any(not policy.matches(key, paths) for key in policy.changed(previous, entries)):
                raise forbidden()
        commits.append(item)
    if not rows:
        policy.tree(path, new)
    return commits, storage.pack(path, [new], tips)


def eligible(space, user, branch):
    rule = space.spacerule_set.filter(active=True, branch=branch).first()
    if rule:
        if user.username not in rule.pushers:
            raise forbidden()
        if rule.gatewayupdate_set.filter(
            state__in=["pending", "authorized", "installed", "recovery_required"]
        ).exists():
            raise Unavailable("Outstanding publication")
    return rule


def receive(request, actor, repo, args, options, *, token=None):
    from .delivery import deliver

    if request.headers.get("Content-Encoding"):
        raise invalid()
    old, new, branch = command(options["body"])
    space = token.space if token else None
    destination = space or repo
    path = repository_path(destination)
    with locked(destination) as work, budget(time.monotonic() + HTTP_TIMEOUT, (work.fd,)):
        if space:
            access.settled(space)
            eligible(space, token.user, branch)
        else:
            policy.branch(branch, public=True)
            direct(actor, repo, branch)
            journal.public_clear(repo)
            merges.ensure_resolved(work)
        with storage.stage(work.fd) as stage:
            before = storage.stage_refs(path, stage)
            if before.get("refs/heads/" + branch) != old:
                raise forbidden()
            env = dict(
                options["env"],
                GIT_PROJECT_ROOT=str(stage.parent),
                PATH_INFO=f"/{stage.name}/git-receive-pack",
            )
            result = git(
                *args, "-c", "receive.hideRefs=HEAD", "http-backend", **dict(options, env=env)
            )
            commits, body = inspect(
                stage, before, branch, old, new, None if space else repo.mode_record.paths
            )
        if storage.refs(path).get("refs/heads/" + branch) != old:
            raise Unavailable("Stale receive")
        with transaction.atomic():
            if space:
                current = private(request, repo.pk, space.pk, True)
                if current.pk != token.pk or current.space.version != space.version:
                    raise forbidden()
                user = current.user
                repo_now = current.space.repo
                rule = eligible(current.space, user, branch)
                credential = "space:" + str(current.pk)
            else:
                actor.revalidate()
                repo_now = authorized(actor, pk=repo.pk, capability="can_push")
                direct(actor, repo_now, branch)
                user = actor.user
                credential = access.identity(actor)
                rule = None
            if (
                repo.mode_record.version != repo_now.mode_record.version
                or repo_now.mode_record.mode != "hybrid"
            ):
                raise Problem(409, "mode_changed", "Review the public destination.")
            update = journal.record(
                repo_now, space, user, credential, branch, old, new, body, commits, rule=rule
            )
        journal.finish(update)
    if update.rule_id:
        try:
            deliver(update)
        except (Problem, OSError, DatabaseError):
            # The private ref and job are durable. The operator resumes the exact
            # recorded state, including an already authorized public installation.
            pass
    return result
