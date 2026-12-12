from .access import visible
from .errors import invalid
from .models import Notice

PAGE_SIZE = 50


def notify(repo, kind, subject, event, thread=None):
    recipients = {repo.owner, subject.author}
    if thread:
        recipients.add(thread.author)
    for user in recipients - {event.author}:
        if user.is_active and visible(user).filter(pk=repo.pk).exists():
            Notice.objects.create(
                recipient=user,
                actor=event.author,
                repo=repo,
                kind=kind,
                number=subject.number,
                title=subject.title,
                thread=thread,
                created_at=event.created_at,
            )


def notices(user):
    return Notice.objects.filter(recipient=user, repo__in=visible(user))


def page(user, state, before=None):
    if state not in ("inbox", "done"):
        raise invalid()
    rows = notices(user).filter(state=state).select_related("actor", "repo__owner")
    if before is not None:
        rows = rows.filter(pk__lt=before)
    result = list(rows.order_by("-pk")[: PAGE_SIZE + 1])
    return {
        "next": result[PAGE_SIZE - 1].pk if len(result) > PAGE_SIZE else None,
        "items": [
            {
                "id": row.pk,
                "repo_id": row.repo_id,
                "owner": row.repo.owner.username,
                "repo": row.repo.name,
                "kind": row.kind,
                "number": row.number,
                "title": row.title,
                "thread_id": row.thread_id,
                "actor": row.actor.username,
                "created_at": row.created_at,
                "state": row.state,
            }
            for row in result[:PAGE_SIZE]
        ],
    }
