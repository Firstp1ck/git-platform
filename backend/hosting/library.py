"""Paged personal collections and bounded, SQL-only views of the same repository rows."""

import re
from datetime import timedelta

from django.db.models import Count, Exists, F, OuterRef, Q, Subquery
from django.utils import timezone

from . import languages
from .access import repositories, unrestricted
from .api import endpoint, fields, optional_fields, repo_data
from .discovery import matching, readable, visible_forks
from .errors import invalid
from .membership import slug
from .models import Estimate, LanguageCount, Star

PAGE_SIZE = 25
RECENT_LIMIT = 15
SORTS = {
    "changed": ("-latestchange__at",),
    "name": ("owner__username", "name"),
    "stars": ("-stars",),
    "starred": ("-star_id",),
}
CHOICES = {
    "ownership": ("all", "mine", "others"),
    "visibility": ("all", "public", "private"),
    "role": ("all", "owner", "writer", "reader", "visitor"),
    "kind": ("all", "original", "fork"),
    "days": ("7", "30", "90"),
    "language": languages.SUFFIXES,
    "sort": SORTS,
}
QUERY = (*CHOICES, "q", "owner", "min_stars", "page")


def collection(actor, rows):
    own_star = Star.objects.filter(user=actor.user, repo_id=OuterRef("pk"))
    known = Estimate.objects.filter(
        repo_id=OuterRef("pk"),
        visibility_version=F("repo__visibility_version"),
        repo__pendingreceive__isnull=True,
    ).exclude(repo_id__in=languages.publishing().values("pull__repo_id"))
    return rows.annotate(
        star_id=Subquery(own_star.values("id")),
        is_fork=Exists(visible_forks(actor).filter(target_id=OuterRef("pk"))),
        known=Exists(known),
        stars=Count("star", distinct=True),
    ).select_related("latestchange")


def serialize(request, rows, signals=None):
    rows = list(rows)
    estimates = {repo.pk: [] for repo in rows if repo.known}
    for count in LanguageCount.objects.filter(estimate_id__in=estimates).order_by(
        "-files", "language"
    ):
        estimates[count.estimate_id].append({"language": count.language, "files": count.files})
    items = []
    for repo in rows:
        change = getattr(repo, "latestchange", None)
        row = {
            "repo": repo_data(request, repo),
            "stars": repo.stars,
            "starred": repo.star_id is not None,
            "fork": repo.is_fork,
            "languages": estimates.get(repo.pk),
            "change": {"at": change.at, "kind": change.kind} if change else None,
        }
        if signals is not None:
            row["overlap"] = sorted(signals.intersection(c["language"] for c in row["languages"]))
        items.append(row)
    return items


def with_role(rows, actor, role):
    if role == "all":
        return rows
    if actor.read_only:
        return rows if role == "reader" else rows.none()
    owner = Q(owner=actor.user)
    writer = (Q(direct__isnull=False) & Q(direct="writer")) | Q(team_writer=True)
    member = Q(direct__isnull=False) | Q(team_member=True)
    if actor.scoped:
        writer |= owner
        owner = Q(pk__in=[])
    return rows.filter(
        {
            "owner": owner,
            "writer": ~owner & writer,
            "reader": ~owner & ~writer & member,
            "visitor": ~owner & ~member,
        }[role]
    )


def filtered(rows, actor, data):
    for key, choices in CHOICES.items():
        if key in data and data[key] not in choices:
            raise invalid()
    if "q" in data:
        rows = matching(rows, data["q"])
    if "owner" in data:
        rows = rows.filter(owner__username=slug(data["owner"]))
    ownership = data.get("ownership", "all")
    if ownership == "mine":
        rows = rows.filter(owner=actor.user)
    elif ownership == "others":
        rows = rows.exclude(owner=actor.user)
    if data.get("visibility", "all") != "all":
        rows = rows.filter(visibility=data["visibility"])
    if data.get("kind", "all") != "all":
        rows = rows.filter(is_fork=data["kind"] == "fork")
    if "days" in data:
        rows = rows.filter(latestchange__at__gte=timezone.now() - timedelta(days=int(data["days"])))
    if "min_stars" in data:
        if not re.fullmatch(r"0|[1-9][0-9]{0,17}", data["min_stars"]):
            raise invalid()
        rows = rows.filter(stars__gte=int(data["min_stars"]))
    return with_role(rows, actor, data.get("role", "all"))


@endpoint("GET", atomic_read=True)
def library(request, stars=False):
    actor = request.principal
    data = optional_fields(request, optional=QUERY)
    if not re.fullmatch(r"[1-9][0-9]{0,8}", data.get("page", "1")):
        raise invalid()
    page = int(data.get("page", "1"))
    sort = data.get("sort", "starred" if stars else "changed")
    if sort == "starred" and not stars:
        raise invalid()
    rows = collection(actor, readable(actor) if stars else repositories(actor))
    if stars:
        rows = rows.filter(star_id__isnull=False)
    rows = filtered(rows, actor, data)
    unknown = rows.filter(known=False).count()
    if "language" in data:
        rows = rows.filter(known=True, estimate__languagecount__language=data["language"])
    total = rows.count()
    end = page * PAGE_SIZE
    window = rows.order_by(*SORTS[sort], "-pk")[end - PAGE_SIZE : end]
    return {
        "items": serialize(request, window),
        "page": page,
        "next": page + 1 if total > end else None,
        "total": total,
        "unknown": unknown,
    }


@endpoint("GET", atomic_read=True)
def recent(request):
    actor = request.principal
    data = optional_fields(request, optional=("q",))
    rows = collection(actor, readable(actor)).filter(
        Q(pk__in=repositories(actor)) | Q(star_id__isnull=False)
    )
    if "q" in data:
        rows = matching(rows, data["q"])
    window = list(rows.order_by("-latestchange__at", "-pk")[: RECENT_LIMIT + 1])
    return {"items": serialize(request, window[:RECENT_LIMIT]), "more": len(window) > RECENT_LIMIT}


@endpoint("GET", atomic_read=True)
def feed(request):
    actor = request.principal
    unrestricted(actor)
    fields(request)
    public = collection(actor, readable(actor).filter(visibility="public"))
    sources = public.filter(owner=actor.user)
    candidates = public.exclude(owner=actor.user).filter(star_id__isnull=True)
    signals = set(
        LanguageCount.objects.filter(estimate_id__in=sources.filter(known=True).values("pk"))
        .values_list("language", flat=True)
        .distinct()
    )
    ranked = (
        candidates.filter(known=True, estimate__languagecount__language__in=signals)
        .annotate(shared=Count("estimate__languagecount", distinct=True))
        .order_by("-shared", "-latestchange__at", "-pk")
    )
    return {
        "items": serialize(request, ranked[:PAGE_SIZE], signals),
        "signals": sorted(signals),
        "unknown_sources": sources.filter(known=False).count(),
        "unknown_candidates": candidates.filter(known=False).count(),
    }
