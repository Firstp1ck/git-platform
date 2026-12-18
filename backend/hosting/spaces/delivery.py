"""Project selected text onto public ancestry, then authorize that exact pack once."""

import hashlib
import time
from uuid import uuid4

from django.db import transaction

from .. import languages, merges, receives, reviews
from ..actions import events as actions_events
from ..errors import LIST_LIMIT, Limit, Problem, Unavailable
from ..git import HTTP_TIMEOUT, budget, checked_mode, oid, repository_path
from ..models import GatewayUpdate, SpaceToken
from ..publication import locked
from . import access, journal, policy, storage


def selection(path, commit, rule):
    return policy.selected(policy.tree(path, commit), rule.paths)


def previous(rule):
    last = rule.gatewayupdate_set.filter(state="published").order_by("-sequence").first()
    return last.public_oid if last else None


def inspect(update, private, rule):
    old = policy.tree(private, update.old)
    new = policy.tree(private, update.oid)
    delta = policy.changed(old, new)
    removed = {policy.matches(key, rule.paths) for key in delta if key not in new}
    edited = {policy.matches(key, rule.paths) for key in delta if key in new}
    if (True in removed and False in edited) or (False in removed and True in edited):
        raise policy.conflict("A removal and an edit cross the sharing boundary.")
    history = storage.run(
        private,
        "rev-list",
        "--reverse",
        "--parents",
        "--max-count=257",
        update.oid,
        "^" + update.old,
    )
    parent = update.old
    before = policy.selected(old, rule.paths)
    if len(history.splitlines()) > 256:
        raise Limit()
    for row in history.decode("ascii").splitlines():
        commit, *parents = row.split()
        if parents != [parent]:
            raise policy.conflict("Publication needs a linear history.")
        after = selection(private, commit, rule)
        for key in policy.changed(before, after):
            if key not in before and not rule.additions:
                raise policy.conflict("Adding selected files was not approved.")
            if key not in after and not rule.deletions:
                raise policy.conflict("Removing selected files was not approved.")
            if key in before and key in after and before[key][0] != after[key][0]:
                raise policy.conflict("A selected file changed mode.")
            if key in after:
                policy.text(private, after[key][1])
        before = after
        parent = commit
    if parent != update.oid:
        raise policy.conflict()
    return policy.selected(old, rule.paths), policy.selected(new, rule.paths)


def project(private, public, parent, old, new):
    with storage.stage() as scratch:
        storage.stage_refs(public, scratch, {"refs/heads/parent": parent})
        storage.run(scratch, "read-tree", parent)
        edits = bytearray()
        for key in sorted(old.keys() - new.keys()):
            edits.extend(f"0 {'0' * 40}\t{key}\0".encode())
        for key in sorted(policy.changed(old, new) & new.keys()):
            mode, blob = new[key]
            body = policy.text(private, blob)
            if oid(storage.run(scratch, "hash-object", "-w", "--stdin", body=body)) != blob:
                raise Unavailable("Public content verification")
            edits.extend(f"{mode} {blob}\t{key}\0".encode())
        storage.run(scratch, "update-index", "-z", "--index-info", body=bytes(edits))
        tree = oid(storage.run(scratch, "write-tree"))
        expected = policy.tree(public, parent)
        for key in old:
            expected.pop(key, None)
        expected.update(new)
        if policy.tree(scratch, tree) != expected:
            raise policy.conflict("The selected paths conflict with a public directory.")
        commit = oid(
            storage.run(
                scratch,
                "-c",
                "user.name=Git Platform",
                "-c",
                "user.email=publish@localhost",
                "commit-tree",
                tree,
                "-p",
                parent,
                "-m",
                policy.TITLE,
            )
        )
        body = storage.pack(scratch, [commit], [parent])
        return dict(
            public_oid=commit,
            parent=parent,
            public_pack=body,
            public_digest=hashlib.sha256(body).hexdigest(),
        )


def prepare(update, rule, private, public, expected):
    old, new = inspect(update, private, rule)
    if old == new:
        return None
    parent = expected or rule.target
    if selection(public, parent, rule) != old:
        raise policy.conflict("The previous public projection no longer matches.")
    if update.public_oid:
        if update.parent != parent or not update.public_pack:
            raise Unavailable("Prepared export evidence")
        return {}
    return project(private, public, parent, old, new)


def authorized(update):
    repo, space, rule = update.repo, update.space, update.rule
    mode = checked_mode(repo)
    return (
        mode.mode == "hybrid"
        and mode.version == update.mode_version
        and space.version == update.version
        and not space.sealed
        and rule.active
        and access.can_publish(space, rule.publisher, rule.base)
        and update.actor.username in rule.pushers
        and access.role(space, update.actor) in ("owner", "manager", "contributor")
        and SpaceToken.objects.filter(
            pk=update.credential.removeprefix("space:"),
            user=update.actor,
            space=space,
            scope="write",
            revoked=False,
            version=space.version,
        ).exists()
        and (
            not rule.pull_id
            or rule.pull.lifecycle.state == "open"
            and rule.pull.lifecycle.generation == 1
        )
    )


def hold(update, reason):
    update.state = "held"
    update.detail = reason
    update.public_pack = None
    update.save(update_fields=["state", "detail", "public_pack"])
    if update.rule.active:
        update.rule.active = False
        update.rule.save(update_fields=["active"])
        access.bump(update.space)
    access.audit(update.space, update.actor, "Hold", reason)


def load(pk):
    return GatewayUpdate.objects.select_related(
        "actor", "rule__publisher", "rule__pull__lifecycle", "space__repo", "repo__mode_record"
    ).get(pk=pk)


def install(update):
    rule = update.rule
    expected = previous(rule)
    public = repository_path(update.repo)
    if (expected or rule.target) != update.parent:
        raise Unavailable("Publication parent")
    storage.install(
        public, rule.review, expected, update.public_oid, update.public_pack, update.public_digest
    )
    if update.state == "authorized":
        update.state = "installed"
        update.detail = "Public ref installed. Content may already be public."
        update.save(update_fields=["state", "detail"])
    with transaction.atomic():
        opened = not rule.pull_id
        if opened:
            rule.pull = reviews.create_pull(
                update.repo,
                rule.publisher,
                emit_action_event=False,
                request_id=uuid4(),
                title=policy.TITLE,
                body="",
                head=rule.review,
                base=rule.base,
            )
            rule.save(update_fields=["pull"])
            update.detail = "Public pull request opened."
        else:
            update.detail = "Public pull request updated."
        receives.observe(update.repo, "push", update.created_at)
        actions_events.capture_sql_event(
            update.repo,
            "pull_request",
            "opened" if opened else "synchronize",
            f"hybrid_publish:{update.pk}",
            actor=update.actor,
            occurred_at=update.created_at,
            ref=f"refs/heads/{rule.base}",
            after_oid=update.public_oid,
            peeled_commit=update.public_oid,
            pull_number=rule.pull.number,
            pull_generation=rule.pull.lifecycle.generation,
            head_oid=update.public_oid,
            base_oid=rule.target,
            payload={"origin": "hybrid_publish", "review_branch": rule.review},
        )
        languages.invalidate(update.repo)
        update.state = "published"
        update.public_pack = None
        update.save(update_fields=["state", "detail", "public_pack"])
        access.audit(
            update.space, update.actor, "Publish", f"Public pull request {rule.pull.number}."
        )


def deliver(update):
    with budget(time.monotonic() + HTTP_TIMEOUT, ()):
        process(load(update.pk))


def process(update):
    if update.state not in ("pending", "authorized", "installed"):
        return
    rule = update.rule
    public = repository_path(update.repo)
    private = repository_path(update.space)
    expected = previous(rule)
    reason = None
    prepared = None
    if update.state == "pending":
        try:
            prepared = prepare(update, rule, private, public, expected)
        except (Problem, UnicodeError) as exc:
            if isinstance(exc, Unavailable):
                raise
            reason = str(exc)
    with (
        locked(update.repo) as project,
        locked(update.space) as space,
        budget(time.monotonic() + HTTP_TIMEOUT, (project.fd, space.fd)),
    ):
        update = load(update.pk)
        if update.state in ("authorized", "installed"):
            install(update)
            return
        if update.state != "pending":
            return
        journal.public_clear(update.repo)
        merges.ensure_resolved(project)
        target = storage.tip(public, rule.base)
        if (
            storage.tip(private, rule.branch) != update.oid
            or storage.tip(public, rule.review) != expected
            or not target
            or selection(public, target, rule) != selection(public, rule.target, rule)
        ):
            reason = "The private source, public review or selected target changed."
        if prepared and not reason and not update.public_oid:
            for field, value in prepared.items():
                setattr(update, field, value)
            update.save(update_fields=list(prepared))
        with transaction.atomic():
            update = load(update.pk)
            if not authorized(update):
                reason = "Publication authority, audience or review changed."
            if reason:
                hold(update, reason)
                return
            if prepared is None:
                update.state = "unchanged"
                update.detail = "No selected file changed."
                update.save(update_fields=["state", "detail"])
                return
            if not rule.pull_id and update.repo.pull_set.count() >= LIST_LIMIT:
                hold(update, "The public pull request limit was reached.")
                return
            update.state = "authorized"
            update.detail = "Disclosure authorized. Content may already be public."
            update.save(update_fields=["state", "detail"])
        install(update)
