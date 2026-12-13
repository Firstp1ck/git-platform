"""Reconstruct a reviewed decision under writer locks, then compare SQL inputs at commit."""

import json
import re
import time
from contextlib import ExitStack
from datetime import timedelta

from django.db import transaction
from django.db.models import Count, Max
from django.utils import timezone

from .. import membership
from ..access import digest, forbidden
from ..api import endpoint, fields, positive, read_snapshot, string_fields, unique_fields
from ..collaboration import replay, submission
from ..errors import LIST_LIMIT, Limit, Problem, invalid, missing
from ..files import active_file, attachment
from ..git import HTTP_TIMEOUT, budget, repository_path
from ..models import HybridWriter, Space, SpacePlan, SpacePublisher
from ..publication import locked
from . import access, files, modes, policy, storage

PROJECT = {"mode", "scope", "acknowledge", "delegate", "create"}
KEYS = {
    "mode": "mode name seal",
    "scope": "branches paths",
    "acknowledge": "",
    "delegate": "user enabled",
    "create": "name base",
    "invite": "user team role",
    "consent": "token_id",
    "remove": "user",
    "restore": "",
    "publisher": "user base enabled",
    "copy": "file_id destination",
    "rule": "branch base paths pushers additions deletions",
    "pause": "rule_id",
}


def changed():
    return Problem(409, "plan_changed", "Review a fresh plan before confirming.")


def parse(action, name, raw):
    if action not in KEYS or (action in PROJECT) != (not name):
        raise invalid()
    try:
        values = json.loads(raw, object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        raise invalid() from None
    if not isinstance(values, dict) or set(values) != set(KEYS[action].split()):
        raise invalid()
    for key, value in values.items():
        if key in ("enabled", "additions", "deletions"):
            if type(value) is not bool:
                raise invalid()
        elif key in ("paths", "branches", "pushers"):
            policy.names(value, empty=action == "scope")
        else:
            string_fields({key: value}, [key])
            if key.endswith("_id"):
                positive(value)
    return values


def targets(repo, action, values):
    user = values["user"]
    if action == "invite" and values["team"]:
        if user or values["role"] == "manager":
            raise invalid()
        team = repo.team_set.filter(name=membership.slug(values["team"])).first()
        if not team:
            raise missing()
        rows = list(
            team.teammember_set.order_by("user__username").values_list(
                "user_id", "user__username", "pk", "user__is_active"
            )
        )
        if not rows or any(not row[3] for row in rows):
            raise invalid("Review a nonempty team of active accounts.")
        return [[pk, name, seat] for pk, name, seat, _ in rows]
    member = membership.account(user, removing=action == "remove")
    membership.check_member(repo, member)
    return [[member.pk, user, None]]


def authority(repo, user, action, name, values):
    if action in ("mode", "scope", "delegate", "publisher", "restore"):
        access.owner(repo, user)
    if action == "mode":
        return
    if repo.mode_record.mode != "hybrid":
        raise missing()
    if action == "acknowledge" and not access.is_writer(repo, user):
        raise forbidden()
    if action == "create" and not access.creator(repo, user):
        raise forbidden()
    if action in PROJECT or action == "restore":
        return
    space = access.lookup(repo, name)
    access.require(space, user, "contributor" if action == "consent" else "manager")
    if action == "invite" and values["role"] == "manager":
        access.owner(repo, user)
    if (
        action == "remove"
        and space.spaceseat_set.filter(user__username=values["user"], role="manager").exists()
    ):
        access.owner(repo, user)
    if action == "rule" and not access.can_publish(space, user, values["base"]):
        raise forbidden()
    if action == "copy":
        access.require(access.lookup(repo, values["destination"]), user, "manager")


def snapshot(space):
    access.settled(space)
    audit = space.spaceaudit_set.aggregate(last=Max("id"))["last"]
    return dict(
        id=space.pk,
        name=space.name,
        version=space.version,
        members=access.members(space),
        rules=access.rules(space),
        publishers=access.publishers(space),
        audit=audit,
        updates=space.gatewayupdate_set.count(),
        files=space.spacefile_set.count(),
        pulls=space.spacepull_set.count(),
        comments=space.spacecomment_set.count(),
    )


def sql(actor, repo, action, name, values):
    user = actor.user
    authority(repo, user, action, name, values)
    mode = repo.mode_record
    project = f"{repo.owner.username}/{repo.name}"
    space = access.lookup(repo, name, sealed=action == "restore") if name else None
    readers = {repo.owner.username}
    details = [f"{action} on {project}: " + json.dumps(values, sort_keys=True, ensure_ascii=False)]
    result = dict(
        actor=user.username,
        user_id=user.pk,
        credential=access.identity(actor),
        repo=repo.pk,
        project=project,
        action=action,
        space=name or None,
        input=values,
        mode=mode.mode,
        version=mode.version,
        visibility=repo.visibility_version,
        details=details,
    )
    if space:
        state = result["state"] = snapshot(space)
        readers.update(row["user"] for row in state["members"])
        details.append(f"{space.name} ({space.pk}), audience version {space.version}.")
    if action == "mode":
        modes.validate(values["mode"])
        if values["name"] != project or values["mode"] == mode.mode:
            raise invalid("Type the current owner/name and choose a different mode.")
        modes.clear(repo, values["mode"])
        spaces = list(repo.space_set.filter(sealed=False).order_by("pk"))
        if values["seal"] != ",".join(row.pk for row in spaces):
            raise invalid("List every active space to seal, in ID order.")
        result["seal"] = [[row.pk, row.version, row.name] for row in spaces]
        result["scope"] = [mode.branches, mode.paths]
        result["delegates"] = list(
            repo.hybridwriter_set.filter(delegated=True)
            .order_by("user_id")
            .values_list("user_id", flat=True)
        )
        details.extend(
            f"Seal {row.name} ({row.pk}). Keep its private data and suspend all grants."
            for row in spaces
        )
        if mode.mode == "private":
            details.append(
                "The ordinary Git history, issues, reviews, releases and packages will become public. Create a fresh Hybrid project to keep them private."
            )
        else:
            details.append("Previously public copies cannot be recalled.")
    elif action in ("scope", "acknowledge"):
        if action == "scope":
            policy.validate_paths(values["paths"], empty=True)
            for branch in values["branches"]:
                policy.branch(branch, public=True)
        result["scope"] = [mode.branches, mode.paths]
        details.append(
            "Direct pushes are public. Current branches and paths: " + json.dumps(result["scope"])
        )
    elif action == "create":
        if (
            not values["name"].isprintable()
            or not values["name"].strip()
            or len(values["name"]) > 80
        ):
            raise invalid()
        if values["base"]:
            policy.branch(values["base"])
        readers.add(user.username)
        if repo.space_set.count() >= LIST_LIMIT:
            raise Limit()
    elif action in ("invite", "remove", "delegate", "publisher"):
        people = result["people"] = targets(repo, action, values)
        details.append("Affected accounts: " + ", ".join(row[1] for row in people))
        if action == "invite":
            role = values["role"]
            if role not in access.ROLES[:-1]:
                raise invalid()
            if role == "manager" and not access.delegated(repo, membership.account(values["user"])):
                raise forbidden()
            readers.update(person[1] for person in people)
            artifacts = result["artifacts"] = space.runartifact_set.filter(
                purged=False, expires_at__gt=timezone.now(), run__status="success"
            ).aggregate(count=Count("pk"), latest=Max("pk"))
            details.append(
                "Invitees can read all retained history, deleted Git files, uploads, unexpired workflow artifacts and review conversations. Create a separate space to share less."
            )
            details.append(
                f"{state['updates']} branch updates, {state['files']} uploads, {artifacts['count']} workflow artifacts, "
                f"{state['pulls']} reviews and {state['comments']} comments."
            )
        elif action == "remove":
            readers.discard(values["user"])
            details.append("Remove every seat, revoke credentials and pause affected rules.")
        elif action == "delegate":
            member = membership.account(values["user"])
            if not access.is_writer(repo, member):
                raise forbidden()
            result["delegated"] = access.delegated(repo, member)
            result["managed"] = list(
                repo.space_set.filter(spaceseat__user=member, spaceseat__role="manager")
                .order_by("pk")
                .values_list("pk", flat=True)
            )
            if not values["enabled"]:
                details.append(
                    "Remove management and publishing rights in " + ", ".join(result["managed"])
                )
        else:
            policy.branch(values["base"], public=True)
            if access.role(space, membership.account(values["user"])) != "manager":
                raise forbidden()
            details.append("Publication applies only to this space and public target.")
    elif action == "copy":
        dest = access.lookup(repo, values["destination"])
        if dest == space:
            raise invalid()
        row = files.lookup(space, positive(values["file_id"]))
        active_file(row)
        result["destination"] = snapshot(dest)
        result["file"] = [row.number, row.filename, row.size, row.sha256]
        details.extend(
            [
                f"Copy {row.filename}, {row.size} bytes, SHA-256 {row.sha256}.",
                "Source readers: " + ", ".join(sorted(readers)),
            ]
        )
        readers = {r["user"] for r in result["destination"]["members"]}
        details.append(f"Independent copy in {dest.name} for " + ", ".join(sorted(readers)))
    elif action == "consent":
        token = space.spacetoken_set.filter(
            number=values["token_id"], user=user, revoked=False, scope="write"
        ).first()
        if not token:
            raise missing()
        result["consent"] = token.version
        details.append(
            "Renew write access for this audience. Future matching contents become public without another prompt."
        )
        details.extend(
            json.dumps(rule, sort_keys=True) for rule in state["rules"] if rule["active"]
        )
    elif action == "rule":
        policy.branch(values["branch"])
        policy.branch(values["base"], public=True)
        policy.validate_paths(values["paths"])
        if space.spacerule_set.filter(branch=values["branch"], active=True).exists():
            raise policy.conflict("Pause the existing rule first.")
        for username in values["pushers"]:
            access.require(space, membership.account(username), "contributor")
        details.extend(
            [
                "Future matching file contents will be public without another prompt, including copied text. Public jobs and events can run.",
                f"New public pull request sponsored by {user.username}. Commit: {policy.TITLE} by {policy.IDENTITY}.",
            ]
        )
    elif action == "pause":
        if not space.spacerule_set.filter(number=values["rule_id"], active=True).exists():
            raise changed()
        details.append("No further exports. Previously authorized bytes may already be public.")
    elif action == "restore":
        details.append(
            "Restore retained history to the owner alone. Grants and automatic publication remain off."
        )
    if action in ("invite", "remove", "consent", "rule", "restore"):
        details.append("Current seats: " + json.dumps(state["members"], sort_keys=True))
    result["readers"] = sorted(readers)
    return result


def evidence(repo, decision):
    action = decision["action"]
    values = decision["input"]
    result = {}
    if action == "mode":
        public = repository_path(repo)
        result["refs"] = storage.refs(public)
        if len(result["refs"]) > LIST_LIMIT:
            raise Limit()
    if action in ("create", "publisher", "rule") and values["base"] and values.get("enabled", True):
        target = result["target"] = storage.tip(repository_path(repo), values["base"])
        if not target:
            raise policy.conflict("Choose an existing public branch.")
    if action in ("invite", "restore", "rule"):
        space = access.lookup(repo, decision["space"], sealed=action == "restore")
        private = repository_path(space)
        result["refs"] = storage.refs(private) if space.provisioned else {}
        if action == "rule":
            source = result["source"] = result["refs"].get("refs/heads/" + values["branch"])
            if not source:
                raise policy.conflict("Push a private branch first.")
            result["selection"] = policy.review_baseline(
                private, repository_path(repo), source, target, values["paths"]
            )
            if not result["selection"] and not values["additions"]:
                raise policy.conflict("No selected file exists and additions are disabled.")
    return result


def preview_data(plan):
    decision = plan.decision
    details = list(decision["details"])
    if decision["git"]:
        details.append("Reviewed Git history: " + json.dumps(decision["git"], sort_keys=True))
    return dict(
        plan=plan.pk,
        sha256=plan.sha256,
        expires_at=plan.expires_at,
        details=details,
        **{key: decision[key] for key in ("actor", "project", "action", "space", "readers")},
    )


def fingerprint(decision):
    return digest(json.dumps(decision, sort_keys=True, separators=(",", ":")))


def get_plan(actor, repo, key):
    plan = SpacePlan.objects.filter(actor=actor.user, repo=repo, pk=key).first()
    if not plan or not re.fullmatch(access.OPAQUE, key):
        raise missing()
    d = plan.decision
    if d["credential"] != access.identity(actor):
        raise forbidden()
    authority(repo, actor.user, d["action"], d["space"], d["input"])
    return plan


@endpoint("GET", atomic_read=True)
def detail(request, repo, name):
    fields(request)
    actor = request.principal
    plan = get_plan(actor, access.project(actor, repo.pk), name)
    if plan.expires_at <= timezone.now():
        raise changed()
    return preview_data(plan)


@endpoint("POST", post=None)
def preview(request, repo):
    actor = request.principal
    data = fields(request, "action", "space", "input")
    action, name = data["action"], data["space"]
    if request.META.get("QUERY_STRING"):
        raise invalid()
    values = parse(action, name, data["input"])
    return process(actor, repo, action, name, values)


@endpoint("POST", post=None)
def confirm(request, repo):
    actor = request.principal
    attempt, data = submission(request, "plan", "sha256")
    repo = access.project(actor, repo.pk)
    plan = get_plan(actor, repo, data["plan"])
    if plan.sha256 != data["sha256"]:
        replay(attempt)
        raise changed()
    decision = plan.decision
    return process(
        actor, repo, decision["action"], decision["space"], decision["input"], plan, attempt
    )


def process(actor, repo, action, name, values, plan=None, attempt=None):
    with ExitStack() as stack:
        work = stack.enter_context(locked(repo))
        repo = access.project(actor, repo.pk)
        authority(repo, actor.user, action, name, values)
        if attempt and (saved := replay(attempt)):
            if action == "create":
                access.require(access.lookup(repo, saved["space"]), actor.user, "manager")
            return saved
        if plan and repo.mode_record.mode != plan.decision["mode"]:
            raise Problem(409, "mode_changed", "Review the current mode.")
        if plan and (plan.receipt_id or plan.expires_at <= timezone.now()):
            raise changed()
        transitioning = action == "mode" and plan is not None
        if transitioning:
            stack.enter_context(modes.fence(repo, plan))

        def refresh():
            if transitioning:
                return modes.draining_project(actor, repo, plan)
            return access.project(actor, repo.pk)

        ids = [name] if name else []
        if action == "copy":
            ids.append(values["destination"])
        if action in ("mode", "delegate"):
            ids = list(repo.space_set.filter(sealed=False).values_list("pk", flat=True))
        fds = [work.fd]
        for space in repo.space_set.filter(pk__in=ids).order_by("pk"):
            fds.append(stack.enter_context(locked(space)).fd)
        stack.enter_context(budget(time.monotonic() + HTTP_TIMEOUT, tuple(fds)))
        with read_snapshot():
            repo = refresh()
            base = sql(actor, repo, action, name, values)
        decision = dict(
            **base, git=evidence(repo, base), nonce=plan.pk if plan else storage.opaque()
        )
        if plan and fingerprint(decision) != plan.sha256:
            raise changed()
        seed = None
        if plan and action == "create" and values["base"]:
            seed = stack.enter_context(storage.stage(*fds, branch=values["base"]))
            storage.seed(
                repository_path(repo),
                seed,
                {"refs/heads/" + values["base"]: decision["git"]["target"]},
            )
            storage.sync_tree(seed)
        with transaction.atomic():
            repo = refresh()
            if sql(actor, repo, action, name, values) != base:
                raise changed()
            now = timezone.now()
            if not plan:
                rows = SpacePlan.objects.filter(actor=actor.user, receipt=None)
                rows.filter(expires_at__lte=now, repo__mode_record__move__isnull=True).delete()
                if rows.filter(expires_at__gt=now).count() >= 64:
                    raise Limit()
                return preview_data(
                    rows.create(
                        id=decision["nonce"],
                        repo=repo,
                        actor=actor.user,
                        decision=decision,
                        sha256=fingerprint(decision),
                        expires_at=now + timedelta(minutes=15),
                    )
                )
            if saved := replay(attempt):
                return saved
            plan.refresh_from_db()
            if plan.receipt_id or plan.expires_at <= now:
                raise changed()
            if action == "mode":
                modes.begin(repo, plan, attempt)
            else:
                result = apply(repo, actor.user, decision, seed)
                access.receipt(attempt, {"ok": True, "space": result})
                plan.receipt = attempt
                plan.save(update_fields=["receipt"])
                return attempt.response
        return modes.finish(repo)


def apply(repo, user, d, seed):
    action = d["action"]
    v = d["input"]
    mode = repo.mode_record
    name = d["space"]
    space = access.lookup(repo, name, sealed=action == "restore") if name else None
    if action in ("scope", "acknowledge"):
        if action == "scope":
            mode.branches = v["branches"]
            mode.paths = v["paths"]
            mode.version += 1
            mode.save()
        HybridWriter.objects.update_or_create(
            repo=repo, user=user, defaults={"acknowledged": mode.version}
        )
    elif action == "delegate":
        member = membership.account(v["user"])
        if v["enabled"]:
            HybridWriter.objects.update_or_create(
                repo=repo, user=member, defaults={"delegated": True}
            )
        else:
            HybridWriter.objects.filter(repo=repo, user=member).delete()
    elif action == "create":
        space = Space(id=storage.opaque(), repo=repo, name=v["name"], provisioned=bool(seed))
        if seed:
            path = repository_path(space)
            path.parent.mkdir(mode=0o700, exist_ok=True)
            storage.rename(seed, path)
        space.save(force_insert=True)
        if user.pk != repo.owner_id:
            space.spaceseat_set.create(user=user, role="manager", source="delegation")
    elif action == "invite":
        source = (
            "team:" + v["team"]
            if v["team"]
            else "delegation"
            if v["role"] == "manager"
            else "direct"
        )
        for pk, _, seat in d["people"]:
            space.spaceseat_set.update_or_create(
                user_id=pk, source=source, defaults={"role": v["role"], "membership_id": seat}
            )
        if space.spaceseat_set.count() >= LIST_LIMIT:
            raise Limit()
    elif action == "remove":
        space.spaceseat_set.filter(user_id=d["people"][0][0]).delete()
    elif action == "restore":
        space.sealed = False
        space.save(update_fields=["sealed"])
    elif action == "publisher":
        seat = space.spaceseat_set.get(user__username=v["user"], role="manager")
        rows = SpacePublisher.objects.filter(seat=seat, base=v["base"])
        if v["enabled"]:
            rows.get_or_create(seat=seat, base=v["base"])
        else:
            rows.delete()
    elif action == "copy":
        dest = access.lookup(repo, v["destination"])
        row = files.lookup(space, v["file_id"], content=True)
        active_file(row)
        attachment(row, row.content)
        copied = files.store(dest, user, row.filename, row.sha256, row.content)
        access.audit(dest, user, "Copy", f"Received an independent copy as file {copied.number}.")
    elif action == "consent":
        space.spacetoken_set.filter(number=v["token_id"], user=user).update(version=space.version)
    elif action == "rule":
        rows = space.spacerule_set
        if rows.count() >= LIST_LIMIT:
            raise Limit()
        rows.create(
            number=access.number(rows),
            publisher=user,
            **v,
            baseline=d["git"]["source"],
            target=d["git"]["target"],
            review=policy.PREFIX + storage.opaque(),
        )
    elif action == "pause":
        space.spacerule_set.filter(number=v["rule_id"]).update(active=False)
    if space:
        if action not in ("consent", "create", "copy"):
            access.bump(space)
        detail = f"Copied file {v['file_id']}." if action == "copy" else d["details"][0]
        access.audit(space, user, action.title(), detail)
        return space.pk
