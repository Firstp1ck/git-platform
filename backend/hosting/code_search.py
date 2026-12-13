import re
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from django.conf import settings
from django.http import JsonResponse

from .access import authorized
from .api import endpoint, read_snapshot, repo_data
from .browse import is_safe_branch, matches, validate_query
from .collaboration import optional_fields, positive
from .discovery import readable, visible_forks
from .errors import Limit, Problem, Unavailable, invalid
from .git import READ_TIMEOUT, GitFailure, git

PAGE_SIZE = 5
ROW_LIMIT = 1_572_864
PAGE_LIMIT = 8 * 1024**2
DECLARATION = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?(?:declare\s+)?"
    r"(?:(?:async\s+)?(?:def\s+|function(?:\s*\*\s*|\s+))|(?:abstract\s+)?class\s+)"
    r"([A-Za-z_][A-Za-z0-9_]*)(?![\w$])"
)


def bracket_end(pattern, start):
    # A leading ] is literal. The closing ] of a POSIX character class,
    # equivalence class or collating element does not end the outer set.
    i = start + 1
    if pattern.startswith("^", i):
        i += 1
    if pattern.startswith("]", i):
        i += 1
    while i < len(pattern):
        if pattern[i] == "]":
            return i + 1
        if pattern.startswith(("[:", "[=", "[."), i):
            end = pattern.find(pattern[i + 1] + "]", i + 2)
            if end != -1:
                i = end + 2
                continue
        i += 1
    return i  # Git diagnoses unterminated expressions during the syntax probe.


def validate_regex(q, deadline):
    # Only inspect reserved syntax here. The expression itself is compiled
    # solely by Git, in a supervised child with the shared scan deadline.
    i = 0
    while i < len(q):
        if q[i] == "[":
            i = bracket_end(q, i)
        elif q[i] == "\\":
            if i + 1 < len(q) and q[i + 1] in "123456789":
                raise invalid()
            i += 2
        elif q[i] == "{" and i + 1 < len(q) and q[i + 1] in "0123456789,":
            raise invalid()
        else:
            i += 1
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
    rows = readable(actor).select_related("mode_record")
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
    with read_snapshot():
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
    if (
        ref is not None
        and not is_safe_branch(ref)
        and (
            not ref
            or len(ref.encode()) > 4096
            or git("check-ref-format", "refs/heads/" + ref, missing_ok=True, deadline=deadline)
            is None
        )
    ):
        raise invalid("Expected a branch name.")
    results = {}
    failure = None
    batch = initial[:PAGE_SIZE]
    if len(batch) <= 1:
        try:
            for repo in batch:
                results[repo.pk] = scan(repo, ref, q, mode, deadline)
        except Problem as error:
            failure = error
    else:
        with ThreadPoolExecutor(max_workers=min(len(batch), 4)) as pool:
            futures = [(repo.pk, pool.submit(scan, repo, ref, q, mode, deadline)) for repo in batch]
            for pk, future in futures:
                try:
                    results[pk] = future.result()
                except Problem as error:
                    if failure is None:
                        failure = error
    with read_snapshot():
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
