import re
import tempfile
import time
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.http import JsonResponse

from .access import authorized
from .api import endpoint, repo_data
from .browse import matches, validate_query
from .collaboration import optional_fields, positive
from .discovery import readable, visible_forks
from .errors import Limit, Problem, Unavailable, invalid
from .git import READ_TIMEOUT, GitFailure, git

PAGE_SIZE = 5
ROW_LIMIT = 1_572_864
PAGE_LIMIT = 8 * 1024**2
DECLARATION = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?(?:def|function|class)\s+([A-Za-z_][A-Za-z0-9_]*)\b"
)


def validate_regex(q, deadline):
    # Only inspect reserved syntax here. The expression itself is compiled
    # solely by Git, in a supervised child with the shared scan deadline.
    for token in re.finditer(r"\\.|\{[0-9,]", q):
        if token[0][0] == "{" or token[0][1] in "123456789":
            raise invalid()
    with tempfile.NamedTemporaryFile(dir=settings.DATA) as empty:

        def probe(pattern):
            git(
                "grep",
                "--no-index",
                "--threads=1",
                "-E",
                "-e",
                pattern,
                "--",
                Path(empty.name).name,
                missing_ok=True,
                deadline=deadline,
            )

        try:
            probe(q)
        except GitFailure as error:
            if error.returncode != 128:
                raise
            probe("control")
            raise invalid() from None


def window(actor, repo_id, before):
    if actor.user is not None:
        actor.revalidate()
    if repo_id is not None:
        return [authorized(actor, pk=repo_id)]
    rows = readable(actor)
    if before is not None:
        rows = rows.filter(pk__lt=before)
    return list(rows.order_by("-pk")[: PAGE_SIZE + 1])


def branch(repo, ref, deadline):
    def first(prefix):
        return (
            git(
                "for-each-ref",
                "--count=1",
                "--format=%(refname:strip=2)%00%(objectname)",
                "refs/heads/" + prefix,
                repo=repo,
                deadline=deadline,
            )
            .rstrip(b"\n")
            .partition(b"\0")
        )

    name, _, oid = first(ref or "main")
    if ref is not None:
        if name != ref.encode():
            raise Problem(404, "ref_not_found", "Branch not found.")
    elif name != b"main":
        name, _, oid = first("")
    return name.decode(), oid.decode("ascii")


def failed(status):
    return {"status": status, "ref": None, "oid": None, "items": []}


def scan(repo, ref, q, mode, deadline):
    try:
        name, oid = branch(repo, ref, deadline)
        if not name:
            return failed("empty")
        hits = matches(repo, oid, q, mode=mode, deadline=deadline)
        if mode == "symbol":
            for hit in hits:
                declaration = DECLARATION.match(hit["text"])
                hit["definition"] = bool(declaration and declaration[1] == q)
        return {"status": "ok", "ref": name, "oid": oid, "items": hits}
    except Limit:
        return failed("too_large")
    except Unavailable:
        return failed("unavailable")
    except UnicodeDecodeError:
        return failed("unsupported")
    except Problem as error:
        if error.code == "invalid_input":
            return failed("unsupported")
        raise


def row(request, repo, result):
    metadata = repo_data(request, repo)
    data = {"repo": metadata, **result}
    if len(JsonResponse(data).content) > ROW_LIMIT:
        return {"repo": metadata, **failed("too_large")}
    return data


@endpoint("GET", anonymous=True)
def search(request):
    actor = request.principal
    data = optional_fields(request, "q", "mode", optional=("repo", "ref", "before"))
    repo_id = positive(data["repo"]) if "repo" in data else None
    before = positive(data["before"]) if "before" in data else None
    ref = data.get("ref")
    if (ref is not None and not repo_id) or (repo_id and before):
        raise invalid()
    with transaction.atomic():
        initial = window(actor, repo_id, before)
    q, mode = data["q"], data["mode"]
    validate_query(q)
    deadline = time.monotonic() + READ_TIMEOUT
    if mode == "regex":
        validate_regex(q, deadline)
    elif mode == "symbol":
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,199}", q):
            raise invalid()
    elif mode != "literal":
        raise invalid()
    if ref is not None and (
        not ref
        or len(ref.encode()) > 4096
        or git("check-ref-format", "refs/heads/" + ref, missing_ok=True, deadline=deadline) is None
    ):
        raise invalid("Expected a branch name.")
    results = {}
    failure = None
    try:
        for repo in initial[:PAGE_SIZE]:
            results[repo.pk] = scan(repo, ref, q, mode, deadline)
    except Problem as error:
        failure = error
    with transaction.atomic():
        current = window(actor, repo_id, before)
        if [r.pk for r in current] != [r.pk for r in initial] or any(
            old.visibility_version != new.visibility_version
            for old, new in zip(initial[:PAGE_SIZE], current[:PAGE_SIZE], strict=True)
        ):
            raise Problem(
                503, "service_unavailable", "Repository visibility changed. Repeat the search."
            )
        if failure:
            raise failure
        forks = set(
            visible_forks(actor).filter(target_id__in=results).values_list("target_id", flat=True)
        )
    page = sorted(current[:PAGE_SIZE], key=lambda repo: repo.pk in forks)
    response = JsonResponse(
        {
            "items": [row(request, repo, results[repo.pk]) for repo in page],
            "next": current[PAGE_SIZE - 1].pk if len(current) > PAGE_SIZE else None,
        }
    )
    if len(response.content) > PAGE_LIMIT:
        raise Limit()
    return response
