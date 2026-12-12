import re

from django.contrib.auth.models import User
from django.db.models import Q, Value
from django.db.models.functions import Concat

from .access import auth_required, authorized, named, permissions, repositories, unrestricted
from .api import available_name, endpoint, fields, newest, repo_data
from .collaboration import cursor, optional_fields, positive, record, submission
from .errors import Problem, invalid, missing
from .membership import log, slug
from .models import SOURCES, Activity, Alias, Fork, Profile, Star


def readable(actor):
    return repositories(actor, include_public=True)


def visible_forks(actor):
    return Fork.objects.filter(source__in=readable(actor)).values("target_id")


def repo_page(request, rows, before):
    return newest(rows, before, lambda repo: repo_data(request, repo))


@endpoint("GET", anonymous=True, atomic_read=True)
def explore(request):
    data = optional_fields(request, optional=("q", "kind", "before"))
    actor = request.principal
    public = readable(actor).filter(visibility="public")
    if "q" in data:
        q = data["q"]
        if not re.fullmatch(r"[ -~]{1,129}", q) or not q.strip():
            raise invalid()
        public = public.alias(full_name=Concat("owner__username", Value("/"), "name")).filter(
            full_name__icontains=q
        )
    kind = data.get("kind", "all")
    if kind == "fork":
        public = public.filter(pk__in=visible_forks(actor))
    elif kind == "original":
        public = public.exclude(pk__in=visible_forks(actor))
    elif kind != "all":
        raise invalid()
    return repo_page(request, public, positive(data["before"]) if "before" in data else None)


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
    rows = rows.select_related(
        "actor",
        "repo__owner",
        "issue",
        "issue_comment__issue",
        "pull",
        "comment__pull",
        "thread__pull",
        "reply__thread__pull",
    )
    return newest(rows, cursor(request), activity_data)


@endpoint("GET", anonymous=True, atomic_read=True)
def person(request, user, view=None):
    actor = request.principal
    account = User.objects.filter(username=user).first()
    if account is None:
        raise missing()
    repos = readable(actor)
    owned = repos.filter(owner=account)
    events = Activity.objects.filter(actor=account, repo__in=repos)
    count, contributions = owned.count(), events.count()
    if not (count or contributions or (actor.user == account and not actor.scoped)):
        raise missing()
    if view == "repos":
        return repo_page(request, owned, cursor(request))
    if view == "activity":
        return activity_page(request, events)
    fields(request)
    return {
        "user": user,
        "bio": getattr(getattr(account, "profile", None), "bio", ""),
        "repositories": count,
        "contributions": contributions,
    }


@endpoint("GET", atomic_read=True)
def activity(request):
    actor = request.principal
    repos = readable(actor).filter(Q(pk__in=repositories(actor)) | Q(star__user=actor.user))
    return activity_page(request, Activity.objects.filter(repo__in=repos))
