"""Proposal object transfer. Only the durable pending row may supply an upstream import."""

import hashlib
import json
import stat
import tempfile

from django.conf import settings
from django.db import transaction
from django.db.models import Q

from .errors import GIT_LIMIT, Unavailable, invalid
from .git import git, oid, repository_path
from .models import ProposalRevision

PREFIX = "refs/git-platform/proposals"


def current(pull, *, require_ready=True):
    if not pull.external:
        return None
    row = (
        pull.revisions.defer("pack")
        .annotate(ready=Q(pack__isnull=True))
        .select_related("fork")
        .order_by("-generation")
        .first()
    )
    if row is None or (require_ready and not row.ready):
        raise Unavailable("Published revision")
    return row


def source_ref(pull):
    pin = current(pull)
    return pin.ref if pin else "refs/heads/" + pull.head


def index(run, pack):
    run("index-pack", "--stdin", "--strict", f"--max-input-size={GIT_LIMIT}", body=pack)


def verify(run, head):
    if run("cat-file", "-t", head) != b"commit\n":
        raise Unavailable("Proposal commit verification")
    run("fsck", "--connectivity-only", "--no-reflogs", "--no-dangling", head)


def snapshot(target, source, base, head, changes):
    pack = source.run(
        "pack-objects", "--stdout", "--revs", body=(head + "\n").encode(), limit=GIT_LIMIT
    )
    with tempfile.TemporaryDirectory(dir=settings.DATA) as stage:
        git("init", "--bare", "--template=", "--object-format=sha1", stage)
        env = {"GIT_DIR": stage}

        def run(*args, **options):
            return git(*args, env=env, **options)

        index(run, pack)
        verify(run, head)
        # Only the isolated comparison can see both histories. Quoting
        # keeps ':' in an operator's data directory from adding alternates.
        env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = json.dumps(
            str(repository_path(target.repo) / "objects"), ensure_ascii=False
        )
        common = run("merge-base", base, head, missing_ok=True)
        if common is None:
            raise invalid("Branches need a common ancestor.")
        revision = dict(base_oid=base, head_oid=head, merge_base_oid=oid(common))
        files = list(changes(None, revision, env=env))
        if not files:
            raise invalid("The comparison has no changes.")
        return pack, dict(**revision, files=files)


def check_paths(work, name):
    root = repository_path(work.repo)
    for path in ("HEAD.lock", "packed-refs.lock", name + ".lock"):
        try:
            (root / path).lstat()
        except FileNotFoundError:
            continue
        raise Unavailable("Proposal lock verification")
    path = root
    for part in name.split("/")[:-1]:
        path = path / part
        try:
            if not stat.S_ISDIR(path.lstat().st_mode):
                raise Unavailable("Proposal directory verification")
        except FileNotFoundError:
            break
    try:
        if not stat.S_ISREG((root / name).lstat().st_mode):
            raise Unavailable("Proposal ref verification")
    except FileNotFoundError:
        pass


def inspect_ref(work, name):
    check_paths(work, name)
    if work.run("symbolic-ref", "-q", name, missing_ok=True) is not None:
        raise Unavailable("Proposal ref verification")
    return work.ref(name)


def recover(work):
    row = ProposalRevision.objects.filter(repo=work.repo, pack__isnull=False).first()
    if not row:
        return
    if len(row.pack) != row.size or hashlib.sha256(row.pack).hexdigest() != row.sha256:
        raise Unavailable("Proposal digest verification")
    # Reinstall even if update-ref was acknowledged. Objects may be missing
    # after an interrupted filesystem restore, including the tip itself.
    index(work.run, row.pack)
    verify(work.run, row.head_oid)
    value = inspect_ref(work, row.ref)
    if value is None:
        work.run("update-ref", "--no-deref", row.ref, row.head_oid, "0" * 40)
    if inspect_ref(work, row.ref) != row.head_oid:
        raise Unavailable("Proposal ref verification")
    with transaction.atomic():
        if not ProposalRevision.objects.filter(pk=row.pk, pack__isnull=False).update(pack=None):
            raise Unavailable("Proposal completion")


def verify_all(work):
    pins = dict(ProposalRevision.objects.filter(repo=work.repo).values_list("ref", "head_oid"))
    listing = work.run(
        "for-each-ref", "--format=%(objectname) %(objecttype) %(refname) %(symref)", PREFIX
    )
    expected = {f"{head} commit {ref} ".encode() for ref, head in pins.items()}
    if set(listing.splitlines()) != expected:
        raise Unavailable("Proposal namespace verification")
    for name in pins:
        check_paths(work, name)
    if pins:
        work.run(
            "fsck", "--connectivity-only", "--no-reflogs", "--no-dangling", *set(pins.values())
        )
    return len(pins)
