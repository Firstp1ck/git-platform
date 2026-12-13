import re

from django.contrib.auth.models import User
from django.db.models import Q, Value
from django.db.models.functions import Concat

from .access import (
    accessible,
    annotate_access,
    auth_required,
    authorized,
    followed,
    named,
    permissions,
    public_repositories,
    repositories,
    unrestricted,
)
from .api import PAGE_SIZE, available_name, endpoint, fields, newest, repo_data
from .collaboration import cursor, optional_fields, positive, record, submission
from .errors import Limit, Problem, invalid, missing
from .membership import log, slug
from .models import SOURCES, Activity, Alias, Fork, Pin, PinVersion, Profile, Repository, Star


def readable(actor):
    return repositories(actor, include_public=True)


def visible_forks(actor):
    return Fork.objects.filter(source__in=accessible(actor, include_public=True)).values("target_id")


def repo_page(request, rows, before):
    git_base = request.build_absolute_uri("/git/")
    return newest(rows, before, lambda repo: repo_data(request, repo, git_base=git_base))


def lean_repo_page(request, actor, rows, before):
    if before is not None:
        rows = rows.filter(pk__lt=before)
    ids = list(rows.order_by("-pk").values_list("pk", flat=True)[: PAGE_SIZE + 1])
    page_ids = ids[:PAGE_SIZE]
    if not page_ids:
        return {"next": None, "items": []}
    by_id = {
        repo.pk: repo
        for repo in annotate_access(actor, Repository.objects.filter(pk__in=page_ids))
    }
    git_base = request.build_absolute_uri("/git/")
    return {
        "next": ids[PAGE_SIZE - 1] if len(ids) > PAGE_SIZE else None,
        "items": [repo_data(request, by_id[pk], git_base=git_base) for pk in page_ids],
    }


def matching(rows, q):
    if not re.fullmatch(r"[ -~]{1,129}", q) or not q.strip():
        raise invalid()
    return rows.alias(full_name=Concat("owner__username", Value("/"), "name")).filter(
        full_name__icontains=q
    )


@endpoint("GET", anonymous=True, atomic_read=True)
def explore(request):
    data = optional_fields(request, optional=("q", "kind", "before"))
    actor = request.principal
    public = public_repositories(actor)
    if "q" in data:
        public = matching(public, data["q"])
    kind = data.get("kind", "all")
    if kind == "fork":
        public = public.filter(pk__in=visible_forks(actor))
    elif kind == "original":
        public = public.exclude(pk__in=visible_forks(actor))
    elif kind != "all":
        raise invalid()
    return lean_repo_page(
        request, actor, public, positive(data["before"]) if "before" in data else None
    )


@endpoint("GET", anonymous=True, atomic_read=True)
def resolve(request, owner, name):
    fields(request)
    return repo_data(request, authorized(request.principal, named(owner, name)))


def change_name(repo, owner, name):
    if slug(name) != repo.name:
        available_name(owner, name)
        old = repo.name
        repo.name = name
        repo.save(update_fields=["name"])
        Alias.objects.create(repo=repo, owner=owner, name=old)
        log(repo, owner, "Rename repository", f"{old} -> {name}")
    return {"ok": True}


@endpoint("POST", admin=True, atomic_post=True)
def rename(request, repo):
    attempt, data = submission(request, "name")
    return record(attempt, change_name, repo, request.user, **data)


@endpoint("GET", atomic_read=True)
def social(request, repo):
    fields(request)
    actor = request.principal
    source = readable(actor).filter(forks__target=repo).first()
    can_star = actor.user is not None and not actor.scoped
    return {
        "stars": repo.star_set.count(),
        "starred": actor.user is not None and repo.star_set.filter(user=actor.user).exists(),
        "source": repo_data(request, source) if source else None,
        "can_star": can_star,
        "can_fork": can_star and repo.visibility == "public",
    }


def set_star(repo, user, state):
    if state == "starred":
        Star.objects.get_or_create(repo=repo, user=user)
    elif state == "unstarred":
        Star.objects.filter(repo=repo, user=user).delete()
    else:
        raise invalid()
    return {"ok": True}


@endpoint("POST", post=None, atomic_post=True)
def star(request, repo):
    unrestricted(request.principal)
    attempt, data = submission(request, "state")
    return record(attempt, set_star, repo, request.user, **data)


@endpoint("GET", atomic_read=True)
def starred(request):
    return repo_page(
        request, readable(request.principal).filter(star__user=request.user), cursor(request)
    )


@endpoint("GET", atomic_read=True)
def stargazers(request, repo):
    if not request.principal.user:
        raise auth_required()
    if permissions(request.principal, repo).role == "visitor":
        raise Problem(403, "forbidden", "Only members can see stargazers.")
    return newest(
        repo.star_set.select_related("user"),
        cursor(request),
        lambda row: {"id": row.pk, "user": row.user.username},
    )


def edit(user, bio):
    if len(bio) > 500:
        raise invalid()
    Profile.objects.update_or_create(user=user, defaults={"bio": bio})
    return {"ok": True}


@endpoint("POST", atomic_post=True)
def profile(request):
    unrestricted(request.principal)
    attempt, data = submission(request, "bio")
    return record(attempt, edit, request.user, **data)


def activity_data(row):
    kind = next(key for key in SOURCES if getattr(row, key + "_id") is not None)
    event = getattr(row, kind)
    thread = event if kind == "thread" else row.reply.thread if kind == "reply" else None
    if thread:
        subject = thread.pull
    elif kind == "issue_comment":
        subject = event.issue
    elif kind == "comment":
        subject = event.pull
    else:
        subject = event
    return {
        "id": row.pk,
        "actor": row.actor.username,
        "repo_id": row.repo_id,
        "owner": row.repo.owner.username,
        "repo": row.repo.name,
        "kind": kind,
        "number": subject.number,
        "title": subject.title,
        "thread_id": thread.pk if thread else None,
        "created_at": event.created_at,
    }


def activity_page(request, rows):
    before = cursor(request)
    if before is not None:
        rows = rows.filter(pk__lt=before)
    ids = list(rows.order_by("-pk").values_list("pk", flat=True)[: PAGE_SIZE + 1])
    page_ids = ids[:PAGE_SIZE]
    if not page_ids:
        return {"next": None, "items": []}
    hydrated = (
        Activity.objects.filter(pk__in=page_ids)
        .select_related(
            "actor",
            "repo__owner",
            "issue",
            "issue_comment__issue",
            "pull",
            "comment__pull",
            "thread__pull",
            "reply__thread__pull",
        )
        .order_by("-pk")
    )
    return {
        "next": ids[PAGE_SIZE - 1] if len(ids) > PAGE_SIZE else None,
        "items": [activity_data(row) for row in hydrated],
    }


@endpoint("GET", anonymous=True, atomic_read=True)
def person(request, user, view=None):
    actor = request.principal
    account = User.objects.filter(username=user).first()
    if account is None:
        raise missing()
    repos = accessible(actor, include_public=True)
    owned = repos.filter(owner=account)
    events = Activity.objects.filter(actor=account, repo__in=repos)
    count, contributions = owned.count(), events.count()
    pins = public_pins(repos, account)
    if not (
        count or contributions or (actor.user == account and not actor.scoped) or pins.exists()
    ):
        raise missing()
    if view == "repos":
        return lean_repo_page(request, actor, owned, cursor(request))
    if view == "activity":
        return activity_page(request, events)
    fields(request)
    if view == "pins":
        git_base = request.build_absolute_uri("/git/")
        return {
            "items": [
                repo_data(request, repo, git_base=git_base)
                for repo in annotate_access(actor, pins)
            ]
        }
    return {
        "user": user,
        "bio": getattr(getattr(account, "profile", None), "bio", ""),
        "repositories": count,
        "contributions": contributions,
    }


@endpoint("GET", atomic_read=True)
def activity(request):
    return activity_page(request, Activity.objects.filter(repo__in=followed(request.principal)))


def public_pins(repos, account):
    return repos.filter(visibility="public", pin__editor_id=account.pk).order_by("pin__slot")


def pin_version(user):
    return PinVersion.objects.filter(user=user).values_list("version", flat=True).first() or 0


def replace_pins(user, version, ids, confirm):
    if not re.fullmatch(r"0|[1-9][0-9]{0,17}", version) or confirm not in ("", "public"):
        raise invalid()
    selected = [positive(key) for key in ids.split(",")] if ids else []
    if len(selected) != len(set(selected)):
        raise invalid()
    if len(selected) > 12:
        raise Limit()
    if pin_version(user) != int(version):
        raise Problem(
            409, "pins_changed", "Your pins changed. Compare the saved order before trying again."
        )
    pins = Pin.objects.filter(editor_id=user.pk)
    current = list(pins.order_by("slot").values_list("repo_id", flat=True))
    if not current and selected and not confirm:
        raise invalid()
    eligible = Repository.objects.filter(pk__in=selected, ready=True, visibility="public").filter(
        Q(owner=user) | Q(pk__in=Star.objects.filter(user=user).values("repo_id"))
    )
    if eligible.count() != len(selected):
        raise Problem(
            409, "pin_unavailable", "Refresh the list of public repositories you can pin."
        )
    if current != selected:
        PinVersion.objects.get_or_create(user=user, defaults={"version": 0})
        PinVersion.objects.filter(user=user).update(version=int(version) + 1, replacement=selected)
    return {"ok": True}


@endpoint("GET", "POST", atomic_read=True, atomic_post=True)
def pins(request):
    unrestricted(request.principal)
    if request.method == "POST":
        attempt, data = submission(request, "version", "ids", "confirm")
        return record(attempt, replace_pins, request.user, **data)
    fields(request)
    rows = public_pins(readable(request.principal), request.user)
    return {
        "version": pin_version(request.user),
        "items": [repo_data(request, repo) for repo in rows],
    }
