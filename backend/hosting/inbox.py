from .access import Principal, repositories
from .models import Notice


def notify(repo, kind, subject, event, thread=None):
    recipients = {repo.owner, subject.author}
    if thread:
        recipients.add(thread.author)
    for user in recipients - {event.author}:
        if user.is_active and repositories(Principal(user)).filter(pk=repo.pk).exists():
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


def notices(actor):
    return Notice.objects.filter(recipient=actor.user, repo__in=repositories(actor))


def notice_data(row):
    return {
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
