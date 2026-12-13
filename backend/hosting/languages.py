"""Filename estimates. Only scan under the repository writer lock, outside SQLite."""

import logging
import time
from collections import Counter

from django.db import DatabaseError, transaction

from .errors import Limit, Problem, Unavailable
from .git import GitTimeout, git
from .models import Estimate, LanguageCount, MergeAttempt, PendingReceive, Repository
from .publication import locked, oid

logger = logging.getLogger(__name__)

SECONDS = 2
TREE_BYTES = 4 * 1024**2
MAX_FILES = 50_000
SUFFIXES = {
    "c": "c h",
    "cpp": "cc cpp cxx hpp",
    "csharp": "cs",
    "go": "go",
    "java": "java",
    "javascript": "js jsx mjs cjs",
    "kotlin": "kt kts",
    "php": "php",
    "python": "py pyi",
    "ruby": "rb",
    "rust": "rs",
    "shell": "sh bash zsh",
    "swift": "swift",
    "typescript": "ts tsx mts cts",
}
LANGUAGES = {ext.encode(): key for key, names in SUFFIXES.items() for ext in names.split()}


def publishing():
    return MergeAttempt.objects.filter(status__in=("publishing", "recovery_required"))


def branch(repo):
    deadline = time.monotonic() + SECONDS
    for prefix in ("refs/heads/main", "refs/heads/"):
        row = git(
            "for-each-ref",
            "--sort=refname",
            "--count=1",
            "--format=%(objectname) %(refname)",
            prefix,
            repo=repo,
            deadline=deadline,
        )
        # Git matches descendants of a missing main as well.
        if row and (prefix == "refs/heads/" or row.endswith(b" refs/heads/main\n")):
            return oid(row.partition(b" ")[0] + b"\n")
    return ""


def scan(repo, tip):
    counts = Counter()
    if not tip:
        return counts
    deadline = time.monotonic() + SECONDS
    data = git(
        "ls-tree",
        "-r",
        "-z",
        "--full-tree",
        tip,
        repo=repo,
        deadline=deadline,
        limit=TREE_BYTES,
    )
    files = 0
    langs_get = LANGUAGES.get
    monotonic = time.monotonic
    if monotonic() >= deadline:
        raise GitTimeout()
    for index, entry in enumerate(data.split(b"\0")):
        if not entry:
            continue
        if (index & 255) == 0 and monotonic() >= deadline:
            raise GitTimeout()
        tab = entry.find(b"\t")
        if tab == -1:
            raise Unavailable("Filename scan")
        mode = entry[:7]
        if mode != b"100644 " and mode != b"100755 ":
            continue
        files += 1
        if files > MAX_FILES:
            raise Limit()
        slash = entry.rfind(b"/", tab + 1)
        name_start = slash + 1 if slash != -1 else tab + 1
        dot = entry.rfind(b".", name_start)
        if dot > name_start:
            suffix = entry[dot + 1 :]
            language = langs_get(suffix) or langs_get(suffix.lower())
            if language:
                counts[language] += 1
    return counts


def available(repo):
    return (
        Repository.objects.filter(
            pk=repo.pk, ready=True, visibility_version=repo.visibility_version
        ).exists()
        and not PendingReceive.objects.filter(repo=repo).exists()
        and not publishing().filter(pull__repo=repo).exists()
    )


def invalidate(repo):
    Estimate.objects.filter(repo=repo).delete()


def rebuild(work):
    repo = Repository.objects.get(pk=work.repo.pk)
    if not available(repo):
        raise Unavailable("Unresolved writer or changed repository")
    try:
        tip = branch(repo)
        try:
            counts = scan(repo, tip)
        except GitTimeout as error:
            # Only the filename scan deadline is an incomplete estimate.
            raise Limit() from error
    except (Problem, OSError):
        invalidate(repo)
        raise
    with transaction.atomic():
        if not available(repo):
            raise Unavailable("Unresolved writer or changed repository")
        invalidate(repo)
        estimate = Estimate.objects.create(
            repo=repo, visibility_version=repo.visibility_version, tip=tip
        )
        LanguageCount.objects.bulk_create(
            [
                LanguageCount(estimate=estimate, language=key, files=files)
                for key, files in counts.items()
            ]
        )


def refresh(repo, *, work=None):
    """A committed write remains successful even if indexing is unavailable."""
    try:
        if work is not None:
            rebuild(work)
        else:
            with locked(repo) as acquired:
                rebuild(acquired)
    except (DatabaseError, Problem, OSError, Repository.DoesNotExist):
        logger.warning(
            "Repository %s has no current language estimate. Run manage.py refresh_discovery %s.",
            repo.pk,
            repo.pk,
        )
