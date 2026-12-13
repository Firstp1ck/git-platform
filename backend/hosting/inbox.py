from .access import Principal, accessible
from .models import CommunityNotice, Notice


def notify(repo, kind, subject, event, thread=None):
    if kind in ("comment", "thread", "reply") and subject.external:
        deliver(repo, "fork_comment", subject.number, event.author, subject.author_id)
    recipients = {repo.owner, subject.author}
    if thread:
        recipients.add(thread.author)
    for user in recipients - {event.author}:
        if user.is_active and accessible(Principal(user)).filter(pk=repo.pk).exists():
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
    return Notice.objects.filter(recipient=actor.user, repo__in=accessible(actor))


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


def deliver(repo, kind, number, actor, *recipients, topic=None, reply=None):
    for user_id in set(recipients) - {actor.pk}:
        CommunityNotice.objects.create(
            recipient_id=user_id,
            actor=actor,
            repo=repo,
            kind=kind,
            number=number,
            topic=topic,
            reply=reply,
        )
