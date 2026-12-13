"""Repository-specific participation. These grants never change ordinary repository rights."""

from .access import auth_required, forbidden, permissions, unrestricted
from .errors import Problem
from .models import Community, Fork


def configuration(repo):
    return Community.objects.filter(repo=repo).first() or Community(repo=repo)


def closed():
    return Problem(409, "community_closed", "This repository is closed to outside contributions.")


def visibility_changed():
    return Problem(409, "visibility_changed", "Refresh the repository audience.")


def eligible(actor, repo, config=None):
    return (
        actor.user is not None
        and not actor.scoped
        and repo.visibility == "public"
        and (config or configuration(repo)).outside
    )


def require_proposer(actor, repo):
    unrestricted(actor)
    if not eligible(actor, repo):
        raise closed()


def require_post(actor, repo):
    if actor.user is None:
        raise auth_required()
    if not permissions(actor, repo).can_collaborate:
        require_proposer(actor, repo)


def can_comment(actor, repo, pull):
    return permissions(actor, repo).can_collaborate or (
        actor.user is not None
        and actor.user.pk == pull.author_id
        and pull.external
        and eligible(actor, repo)
    )


def require_comment(actor, repo, pull):
    if permissions(actor, repo).can_collaborate:
        return
    if not pull or not pull.external or pull.author_id != actor.user.pk:
        raise forbidden()
    require_proposer(actor, repo)


def sources(repo, actor):
    return Fork.objects.filter(
        source=repo, owner=actor.user, target__owner=actor.user, target__ready=True
    )
