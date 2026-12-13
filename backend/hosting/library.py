"""Paged personal collections and bounded, SQL-only views of the same repository rows."""

import re
from datetime import timedelta

from django.db.models import Count, F, IntegerField, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from . import languages
from .access import (
    accessible,
    annotate_access,
    followed,
    member_condition,
    public_repositories,
    unrestricted,
)
from .api import endpoint, fields, optional_fields, repo_row_data
from .discovery import matching, visible_forks
from .errors import invalid
from .membership import slug
from .models import Grant, LanguageCount, Repository, Star, Team

PAGE_SIZE = 25
RECENT_LIMIT = 15
SORTS = {
    "changed": ("-latestchange__at",),
    "name": ("owner__username", "name"),
    "stars": ("-stars",),
    "starred": ("-star__id",),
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


def estimate_filters(publishing_ids):
    """Return (known_q, unknown_q) using explicit NULL-safe predicates."""
    known_q = Q(estimate__visibility_version=F("visibility_version"), pendingreceive__isnull=True)
    unknown_q = (
        Q(estimate__isnull=True)
        | ~Q(estimate__visibility_version=F("visibility_version"))
        | Q(pendingreceive__isnull=False)
    )
    if publishing_ids:
        known_q &= ~Q(pk__in=publishing_ids)
        unknown_q |= Q(pk__in=publishing_ids)
    return known_q, unknown_q


def star_count_subquery():
    return Coalesce(
        Subquery(
            Star.objects.filter(repo_id=OuterRef("pk"))
            .order_by()
            .values("repo_id")
            .annotate(c=Count("id"))
            .values("c"),
            output_field=IntegerField(),
        ),
        Value(0),
    )


def hydrate_and_serialize(request, actor, page_ids, *, publishing_ids, signals=None):
    """Hydrate metadata, permissions, stars, forks, and languages for the paged rows only."""
    if not page_ids:
        return []
    rows_by_id = {
        row[0]: row
        for row in annotate_access(actor, Repository.objects.filter(pk__in=page_ids)).values_list(
            "pk",
            "owner_id",
            "owner__username",
            "name",
            "visibility",
            "direct",
            "team_member",
            "team_writer",
            "visibility_version",
            "latestchange__at",
            "latestchange__kind",
            "estimate__visibility_version",
            "pendingreceive__repo_id",
        )
    }
    ordered = [rows_by_id[pk] for pk in page_ids if pk in rows_by_id]
    star_stats = {
        row["repo_id"]: (row["c"], row["mine"] > 0)
        for row in Star.objects.filter(repo_id__in=page_ids)
        .values("repo_id")
        .annotate(c=Count("id"), mine=Count("id", filter=Q(user=actor.user)))
    }
    fork_ids = set(
        visible_forks(actor).filter(target_id__in=page_ids).values_list("target_id", flat=True)
    )
    estimates = {}
    for row in ordered:
        pk = row[0]
        vis_ver, est_vis_ver, pending_id = row[8], row[11], row[12]
        if est_vis_ver == vis_ver and pending_id is None and pk not in publishing_ids:
            estimates[pk] = []
    if estimates:
        for estimate_id, language, count_files in LanguageCount.objects.filter(
            estimate_id__in=estimates
        ).order_by("-files", "language").values_list("estimate_id", "language", "files"):
            estimates[estimate_id].append({"language": language, "files": count_files})

    git_base = request.build_absolute_uri("/git/")
    items = []
    for row in ordered:
        pk = row[0]
        stars, starred = star_stats.get(pk, (0, False))
        change_at, change_kind = row[9], row[10]
        entry = {
            "repo": repo_row_data(actor, git_base, *row[:8]),
            "stars": stars,
            "starred": starred,
            "fork": pk in fork_ids,
            "languages": estimates.get(pk),
            "change": {"at": change_at, "kind": change_kind} if change_at is not None else None,
        }
        if signals is not None:
            entry["overlap"] = sorted(
                signals.intersection(c["language"] for c in entry["languages"])
            )
        items.append(entry)
    return items


def with_role(rows, actor, role):
    if role == "all":
        return rows
    if actor.read_only:
        return rows if role == "reader" else rows.none()
    owner = Q(owner=actor.user)
    writer = Q(
        pk__in=Grant.objects.filter(user=actor.user, role=Grant.Role.WRITER).values("repo_id")
    ) | Q(
        pk__in=Team.objects.filter(
            teammember__user=actor.user, role=Grant.Role.WRITER
        ).values("repo_id")
    )
    member = member_condition(actor.user)
    if actor.scoped:
        writer |= owner
        owner = Q(pk__in=[])
    return rows.filter(
        {
            "owner": owner,
            "writer": ~owner & writer,
            "reader": ~owner & ~writer & member,
            "visitor": ~member,
        }[role]
    )


def filtered(rows, actor, data, *, sort):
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
    kind = data.get("kind", "all")
    if kind == "fork":
        rows = rows.filter(pk__in=visible_forks(actor))
    elif kind == "original":
        rows = rows.exclude(pk__in=visible_forks(actor))
    if "days" in data:
        rows = rows.filter(latestchange__at__gte=timezone.now() - timedelta(days=int(data["days"])))
    if "min_stars" in data:
        if not re.fullmatch(r"0|[1-9][0-9]{0,17}", data["min_stars"]):
            raise invalid()
        rows = rows.annotate(stars=star_count_subquery()).filter(stars__gte=int(data["min_stars"]))
    elif sort == "stars":
        rows = rows.annotate(stars=star_count_subquery())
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
    publishing_ids = set(languages.publishing().values_list("pull__repo_id", flat=True))
    known_q, unknown_q = estimate_filters(publishing_ids)
    rows = accessible(actor, include_public=True) if stars else accessible(actor)
    if stars:
        rows = rows.filter(star__user=actor.user)
    rows = filtered(rows, actor, data, sort=sort)
    if "language" in data:
        unknown = rows.filter(unknown_q).count()
        rows = rows.filter(known_q, estimate__languagecount__language=data["language"])
        total = rows.count()
    else:
        counts = rows.aggregate(total=Count("pk"), unknown=Count("pk", filter=unknown_q))
        total, unknown = counts["total"], counts["unknown"]
    end = page * PAGE_SIZE
    start = end - PAGE_SIZE
    page_ids = (
        list(rows.order_by(*SORTS[sort], "-pk").values_list("pk", flat=True)[start:end])
        if total > start
        else []
    )
    return {
        "items": hydrate_and_serialize(request, actor, page_ids, publishing_ids=publishing_ids),
        "page": page,
        "next": page + 1 if total > end else None,
        "total": total,
        "unknown": unknown,
    }


@endpoint("GET", atomic_read=True)
def recent(request):
    actor = request.principal
    data = optional_fields(request, optional=("q",))
    publishing_ids = set(languages.publishing().values_list("pull__repo_id", flat=True))
    rows = followed(actor)
    if "q" in data:
        rows = matching(rows, data["q"])
    page_ids = list(
        rows.order_by("-latestchange__at", "-pk").values_list("pk", flat=True)[: RECENT_LIMIT + 1]
    )
    return {
        "items": hydrate_and_serialize(
            request, actor, page_ids[:RECENT_LIMIT], publishing_ids=publishing_ids
        ),
        "more": len(page_ids) > RECENT_LIMIT,
    }


@endpoint("GET", atomic_read=True)
def feed(request):
    actor = request.principal
    unrestricted(actor)
    fields(request)
    publishing_ids = set(languages.publishing().values_list("pull__repo_id", flat=True))
    known_q, unknown_q = estimate_filters(publishing_ids)
    public = public_repositories(actor)
    sources = public.filter(owner=actor.user)
    starred_ids = Star.objects.filter(user=actor.user).values("repo_id")
    candidates = public.exclude(owner=actor.user).exclude(pk__in=starred_ids)
    signals = set(
        LanguageCount.objects.filter(estimate_id__in=sources.filter(known_q).values("pk"))
        .values_list("language", flat=True)
        .distinct()
    )
    ranked_ids = (
        list(
            candidates.filter(known_q, estimate__languagecount__language__in=signals)
            .annotate(shared=Count("estimate__languagecount"))
            .order_by("-shared", "-latestchange__at", "-pk")
            .values_list("pk", flat=True)[:PAGE_SIZE]
        )
        if signals
        else []
    )
    unknowns = public.aggregate(
        unknown_sources=Count("pk", filter=Q(owner=actor.user) & unknown_q),
        unknown_candidates=Count(
            "pk", filter=~Q(owner=actor.user) & ~Q(pk__in=starred_ids) & unknown_q
        ),
    )
    return {
        "items": hydrate_and_serialize(
            request, actor, ranked_ids, publishing_ids=publishing_ids, signals=signals
        ),
        "signals": sorted(signals),
        "unknown_sources": unknowns["unknown_sources"],
        "unknown_candidates": unknowns["unknown_candidates"],
    }
