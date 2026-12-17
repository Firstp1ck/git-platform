"""Public API v1 descriptors. No installation or caller data belongs here."""

from . import advice, code_search, issues, landing, library, proposals
from .api import (
    PAGE_SIZE,
    PROJECTION_LIMIT,
    PROJECTION_QUERY,
    PULL_FIELDS,
    REPO_FIELDS,
    endpoint,
    fields,
)
from .errors import GIT_LIMIT, JSON_LIMIT, LIST_LIMIT, invalid
from .files import UPLOAD_LIMIT
from .mirrors import views as mirrors

REPO = "/repos/{id}"
PULL = REPO + "/pulls/{number}"
ISSUE = REPO + "/issues/{number}"
THREAD = PULL + "/threads/{thread_id}"
RELEASE = REPO + "/releases/{release_id}"
AUTO = REPO + "/automation"
FLOW = AUTO + "/workflows/{workflow_id}"
RUN = AUTO + "/runs/{run_id}"
ACTIONS = REPO + "/actions"
ACTION_POLICY = ACTIONS + "/{policy_id}"
ACTION_RUN = ACTIONS + "/runs/{run_id}"
INTEGRATIONS = REPO + "/integrations"
CONTRIBUTION = INTEGRATIONS + "/contributions/{contribution_id}"
DELIVERY = INTEGRATIONS + "/deliveries/{delivery_id}"


def get(path, access, *query, response="object", paging=None, selection=(), client=True):
    return {
        "path": path,
        "method": "GET",
        "access": access,
        "query": sorted(query),
        "body": [],
        "response": response,
        "paging": paging,
        "fields": sorted(selection),
        "replay": "none",
        "client": client,
    }


def page(path, access, *query, size=PAGE_SIZE, order="descending", selection=(), client=True):
    params = PROJECTION_QUERY if selection else ("before", *query)
    return get(
        path,
        access,
        *params,
        response="items",
        selection=selection,
        client=client,
        paging={"cursor": "before", "order": order, "max": size, "opt_in": bool(selection)},
    )


def post(path, access, *body, replay="receipt", client=False):
    if replay in ("receipt", "pull", "comment") and body != ("$bytes",):
        body = (*body, "request_id")
    return {
        "path": path,
        "method": "POST",
        "access": access,
        "query": [],
        "body": sorted(body),
        "response": "object",
        "paging": None,
        "fields": [],
        "replay": replay,
        "client": client,
    }


def operations():
    space = REPO + "/spaces/{name}"
    yield post("/repositories", "account", "mode", "name")
    yield get(REPO + "/mode", "read")
    yield post(REPO + "/space-preview", "account", "action", "space", "input", replay="none")
    yield post(REPO + "/space-confirm", "account", "plan", "sha256")
    yield get(REPO + "/space-plans/{name}", "account", client=False)
    yield get(REPO + "/spaces", "account", response="items", client=False)
    yield get(space, "account", client=False)
    for path in ("branches", "audit", "status", "files", "pulls"):
        yield get(space + "/" + path, "account", response="items", client=False)
    for path in ("tree", "blob"):
        yield get(space + "/" + path, "account", "ref", "path", client=False)
    yield post(
        space + "/tokens",
        "session",
        "scope",
        "password",
        "version",
        "issuance_id",
        replay="issuance",
    )
    yield post(space + "/tokens/{token_id}/revoke", "account", "version")
    yield page(space + "/artifacts", "account", client=False)
    yield get(space + "/artifacts/{file_id}", "account", client=False)
    yield get(space + "/artifacts/{file_id}/content", "account", response="bytes", client=False)
    yield post(space + "/files", "account", "$bytes")
    yield get(space + "/files/{file_id}", "account", client=False)
    yield get(space + "/files/{file_id}/content", "account", response="bytes", client=False)
    yield post(space + "/files/{file_id}/withdraw", "account", "version")
    yield post(
        space + "/pulls",
        "account",
        "version",
        "base",
        "head",
        "base_oid",
        "head_oid",
        "title",
        "body",
    )
    yield get(space + "/pulls/{number}", "account", client=False)
    yield post(
        space + "/pulls/{number}/actions",
        "account",
        "version",
        "generation",
        "base_oid",
        "head_oid",
        "action",
        "body",
    )
    yield get("/schema", "public")
    topic = REPO + "/discussions/{number}"
    yield page("/community-inbox", "participant", size=25)
    yield get(REPO + "/community", "read")
    yield post(REPO + "/community", "owner", "version", "outside")
    yield page(REPO + "/discussions", "read", "q", "category", "state", size=25)
    yield post(
        REPO + "/discussions", "participant", "category", "title", "body", "visibility_version"
    )
    yield get(topic, "read")
    yield post(topic + "/replies", "participant", "body", "visibility_version")
    yield post(topic + "/answer", "participant", "reply_id", "version")
    yield post(topic + "/state", "push", "state", "version")
    yield post(topic + "/moderate", "push", "reply_id", "hidden", "version")
    yield get(REPO + "/fork-sources", "account", response="items")
    yield get(REPO + "/fork-preview", "account", *proposals.SELECTION, "number")
    yield post(REPO + "/fork-pulls", "account", *proposals.PUBLICATION, "title", "body")
    yield post(PULL + "/fork-revisions", "account", *proposals.PUBLICATION)
    yield get("/account/identity", "bearer")
    yield get("/session", "session", client=False)
    yield post("/login", "recovery", "username", "password", replay="none")
    yield post("/logout", "session", replay="none")
    yield post("/recover", "recovery", "username", "password", "code", replay="none")
    yield post("/account/recovery", "session", "password", replay="none")
    for kind in ("tokens", "package-tokens", "dispatch-tokens"):
        path = "/account/" + kind
        target = "workflow_id" if kind == "dispatch-tokens" else "scope"
        yield page(path, "account", client=False)
        yield post(path, "session", "issuance_id", "password", "repo_id", target, replay="issuance")
        yield post(path + "/{token_id}/revoke", "session", "password", replay="none")

    yield page("/account/forks", "account")
    yield post("/account/forks/{target_id}/cancel", "account", "name")
    yield post("/account/profile", "account", "bio", client=True)
    yield page("/activity", "member")
    yield page("/explore", "public", "q", "kind")
    yield page("/starred", "member")
    for path in ("/library", "/library/stars"):
        yield get(
            path,
            "member",
            *library.QUERY,
            paging={
                "cursor": "page",
                "order": "ascending",
                "max": library.PAGE_SIZE,
                "opt_in": False,
            },
        )
    yield get("/feed", "account")
    yield get("/recent", "member", "q")
    yield get("/themes", "public")
    yield get("/account/appearance", "account")
    yield post("/account/appearance", "account", "version", "settings")
    yield get("/account/pins", "account")
    yield post("/account/pins", "account", "confirm", "ids", "version")
    yield get("/people/{user}/pins", "public", response="items")
    yield get(REPO + "/overview", "read", "ref")
    yield page("/notifications", "member", "state")
    yield post("/notifications/{notice_id}/state", "collaborate", "state", client=True)
    yield get("/people/{user}", "public")
    yield page("/people/{user}/repos", "public")
    yield page("/people/{user}/activity", "public")
    yield get("/resolve/{owner}/{name}", "public")
    yield page(
        "/search/code",
        "public",
        "q",
        "mode",
        "ref",
        "repo",
        size=code_search.PAGE_SIZE,
        order="ranked",
    )

    yield page("/repos", "member", size=PROJECTION_LIMIT, selection=REPO_FIELDS)
    yield post("/repos", "account", "name", replay="none")
    yield get(REPO, "read")
    yield get(REPO + "/branches", "read", response="items")
    yield get(REPO + "/branch", "read", "name")
    yield get(REPO + "/blob", "read", "path", "ref")
    yield get(REPO + "/tree", "read", "path", "ref", response="items")
    yield get(REPO + "/search", "read", "q", "ref", response="items")
    yield get(REPO + "/social", "read")
    yield post(REPO + "/star", "account", "state", client=True)
    yield page(REPO + "/stargazers", "member")
    yield post(REPO + "/forks", "account", "name")
    yield post(REPO + "/rename", "owner", "name")
    yield get(
        REPO + "/access",
        "owner",
        "after",
        paging={
            "cursor": "after",
            "order": "ascending",
            "max": LIST_LIMIT,
            "opt_in": False,
        },
    )
    yield post(REPO + "/access", "owner", "role", "user")
    yield post(REPO + "/visibility", "owner", "visibility", "confirm")
    yield post(REPO + "/teams", "owner", "name", "role")
    yield post(REPO + "/teams/members", "owner", "name", "user", "action")
    yield post(REPO + "/requests", "account")
    yield post(REPO + "/requests/decision", "owner", "user", "decision")
    yield page(REPO + "/audit", "owner")

    yield page(REPO + "/issues", "read", size=PROJECTION_LIMIT, selection=issues.ISSUE_FIELDS)
    yield post(REPO + "/issues", "collaborate", "body", "title", client=True)
    yield get(ISSUE, "read")
    yield post(ISSUE + "/comments", "collaborate", "body", client=True)
    yield post(ISSUE + "/links", "push", "action", "kind", "target", client=True)
    yield post(ISSUE + "/state", "push", "state", client=True)
    yield get(REPO + "/projects", "read", response="items")
    yield post(REPO + "/projects", "push", "name", client=True)
    yield get(REPO + "/project-targets", "push", "kind", "lifecycle", response="items")
    yield get(REPO + "/projects/{project_id}", "read", "lifecycle", response="items")
    yield post(
        REPO + "/projects/{project_id}/items", "push", "kind", "number", "column", client=True
    )

    yield page(REPO + "/pulls", "read", size=PROJECTION_LIMIT, selection=PULL_FIELDS)
    yield post(REPO + "/pulls", "push", "base", "head", "title", "body", replay="pull", client=True)
    yield get(PULL, "read")
    yield get(PULL + "/files", "read")
    yield get(PULL + "/patch", "read", "path", "base_oid", "head_oid")
    yield get(PULL + "/issues", "read", response="items")
    yield post(
        PULL + "/comments",
        "collaborate",
        "body",
        "base_oid",
        "head_oid",
        replay="comment",
        client=True,
    )
    yield get(PULL + "/threads", "read", response="items")
    yield post(
        PULL + "/threads",
        "collaborate",
        "body",
        "base_oid",
        "head_oid",
        "path",
        "side",
        "line",
        client=True,
    )
    yield post(THREAD + "/replies", "collaborate", "body", client=True)
    yield post(THREAD + "/state", "collaborate", "state", client=True)
    yield get(REPO + "/merge-policy", "owner", "branch")
    yield post(REPO + "/merge-policy", "owner", *landing.INPUTS["merge-policy"])
    yield page(REPO + "/merges", "read")
    yield get(REPO + "/merges/{attempt_id}", "read")
    yield post(REPO + "/merges/{attempt_id}/cancel", "push")
    yield get(PULL + "/review", "read")
    yield page(PULL + "/reviews", "read")
    yield page(PULL + "/checks", "read")
    yield post(PULL + "/checks", "owner", *landing.INPUTS["checks"])
    for action in ("decisions", "state", "merge", "queue"):
        yield post(PULL + "/" + action, "push", *landing.INPUTS[action])

    yield get(REPO + "/tags", "read", response="items")
    yield get(REPO + "/tag", "read", "name")
    yield get(REPO + "/tag/tree", "read", "name", "oid", "path", response="items")
    yield get(REPO + "/tag/blob", "read", "name", "oid", "path")
    yield page(REPO + "/releases", "read")
    yield post(REPO + "/releases", "push", "tag", "oid", "title", "notes", "visibility")
    yield get(RELEASE, "read")
    yield get(REPO + "/package", "read", "name", "version")
    for root, identifier, read, write in (
        (ISSUE + "/attachments", "{file_id}", "member", "collaborate"),
        (PULL + "/attachments", "{file_id}", "member", "collaborate"),
        (RELEASE + "/assets", "{file_id}", "read", "push"),
        (REPO + "/packages", "{package_id}", "read", "push"),
    ):
        yield page(root, read)
        yield post(root, write, "$bytes")
        yield get(root + "/" + identifier, read)
        yield get(root + "/" + identifier + "/content", read, response="bytes", client=False)

    yield get(AUTO + "/workflows", "member", response="items")
    yield post(AUTO + "/workflows", "owner", "name", "version", "definition")
    yield post(
        AUTO + "/workflows/validate", "owner", "name", "version", "definition", replay="none"
    )
    yield get(FLOW, "member")
    yield page(FLOW + "/history", "member")
    yield post(FLOW + "/disable", "owner")
    yield post(FLOW + "/dispatch", "push", "oid")
    yield get(AUTO + "/requirements", "owner", "branch")
    yield post(AUTO + "/requirements", "owner", "branch", "version", "workflows")
    yield page(AUTO + "/runs", "member", "name", "status", "trigger", "ref")
    yield get(RUN, "member")
    yield get(RUN + "/log", "member")
    yield get(RUN + "/artifacts", "member", response="items")
    artifact = RUN + "/artifacts/{file_id}"
    yield get(artifact, "member")
    yield get(artifact + "/content", "member", response="bytes", client=False)
    yield post(artifact + "/promote", "push", "release_id", "sha256", "visibility")
    yield post(RUN + "/rerun", "push")
    yield post(RUN + "/cancel", "push")
    yield post(PULL + "/runs", "push", "workflow_id", *landing.PIN)
    yield get(PULL + "/runner-checks", "member", response="items")

    yield get("/actions/manifest", "public")
    yield post(
        "/actions/supervisor/poll",
        "bearer",
        "machine_id",
        "scope_id",
        "image_digest",
        "protocol_version",
        "enforcement",
        replay="none",
    )
    yield post("/actions/supervisor/claims/{claim_id}/permit", "bearer", "message_id", replay="none")
    yield post(
        "/actions/supervisor/claims/{claim_id}/heartbeat", "bearer", "message_id", replay="none"
    )
    yield post(
        "/actions/supervisor/claims/{claim_id}/observe",
        "bearer",
        "sequence",
        "message_id",
        "kind",
        "job_digest",
        "machine_id",
        "scope_id",
        "payload",
        replay="none",
    )
    yield get(ACTIONS, "member", response="items")
    yield post(ACTIONS + "/validate", "owner", "path", "ref", replay="none")
    yield post(ACTIONS + "/approve", "owner", "path", "ref", "version")
    sources = ACTIONS + "/source-approvals"
    pins = ("policy", "source_commit", "workflow_commit", "fingerprint")
    yield page(sources, "owner")
    yield post(sources, "owner", "consumer_repo", *pins)
    yield post(sources + "/{approval_id}/accept", "owner", "source_repo", *pins)
    yield post(sources + "/{approval_id}/revoke", "owner")
    yield page(ACTIONS + "/events", "member")
    yield page(ACTIONS + "/caches", "member")
    yield get(ACTIONS + "/caches/usage", "member")
    yield post(ACTIONS + "/caches/{cache_id}/delete", "owner")
    yield get(ACTIONS + "/variables", "member", response="items")
    yield get(ACTIONS + "/variables/{name}", "member")
    yield post(ACTIONS + "/variables/{name}", "owner", "value", "version")
    yield post(ACTIONS + "/variables/{name}/delete", "owner", "version")
    yield get(ACTIONS + "/environments", "member", response="items")
    yield get(ACTIONS + "/environments/{name}", "member")
    # receiver may be omitted to keep the environment's current receiver.
    yield post(
        ACTIONS + "/environments/{name}", "owner", "version", "reviewers", "wait_timer", "branch_policy", "patterns", "receiver"
    )
    yield post(ACTIONS + "/environments/{name}/delete", "owner", "version")
    yield get(ACTIONS + "/environments/{name}/variables", "member", response="items")
    yield get(ACTIONS + "/environments/{name}/variables/{variable}", "member")
    yield post(ACTIONS + "/environments/{name}/variables/{variable}", "owner", "value", "version")
    yield post(ACTIONS + "/environments/{name}/variables/{variable}/delete", "owner", "version")
    yield get(ACTIONS + "/secrets", "member", response="items")
    yield post(ACTIONS + "/secrets/{name}", "owner", "value", "version")
    yield post(ACTIONS + "/secrets/{name}/delete", "owner", "version")
    yield get(ACTIONS + "/environments/{name}/secrets", "member", response="items")
    yield post(ACTIONS + "/environments/{name}/secrets/{secret}", "owner", "value", "version")
    yield post(ACTIONS + "/environments/{name}/secrets/{secret}/delete", "owner", "version")
    yield post(ACTIONS + "/dispatches", "push", "event_type", "client_payload")
    yield page(ACTIONS + "/runs", "member")
    yield get(ACTION_RUN, "member")
    yield get(ACTION_RUN + "/graph", "member")
    yield get(ACTION_RUN + "/logs", "member")
    yield post(ACTION_RUN + "/cancel", "push")
    yield post(ACTION_RUN + "/rerun", "push")
    yield get(ACTION_RUN + "/pending_deployments", "member")
    yield post(ACTION_RUN + "/pending_deployments", "collaborate", "environments", "gates", "state", "comment")
    yield get(ACTION_RUN + "/artifacts", "member", response="items")
    yield get(ACTION_RUN + "/artifacts/{artifact_id}/content", "member", response="bytes", client=False)
    yield page(ACTIONS + "/deployments", "member", "environment")
    yield get(ACTIONS + "/deployments/{deployment_id}", "member")
    yield post(ACTIONS + "/deployments/{deployment_id}/resolve", "owner", "state", "comment", "attempts")
    yield get(ACTIONS + "/required_jobs", "owner", "branch")
    yield post(ACTIONS + "/required_jobs", "owner", "branch", "version", "jobs", "queue")
    yield get(PULL + "/required_jobs", "member")
    yield get(PULL + "/actions/fork_approvals", "member", response="items")
    yield post(PULL + "/actions/fork_approvals", "push", "generation", "head_oid")
    yield post(ACTION_RUN + "/artifacts/{artifact_id}/promote", "push", "release_id", "filename", "sha256", "visibility")
    yield get(ACTION_POLICY, "member")
    yield page(ACTION_POLICY + "/history", "member")
    yield post(ACTION_POLICY + "/disable", "owner")
    yield post(ACTION_POLICY + "/dispatch", "push", "ref", "inputs")

    path = REPO + "/mirrors"
    yield get(path, "owner")
    yield post(path, "owner", *mirrors.CREATE)
    for action, keys in mirrors.CONTROLS.items():
        yield post(path + "/{mirror_id}/" + action, "owner", *keys)
    yield get(INTEGRATIONS + "/extensions", "owner")
    yield get(INTEGRATIONS + "/hooks", "owner", response="items")
    yield post(
        INTEGRATIONS + "/hooks",
        "owner",
        "name",
        "generation",
        "origin",
        "revision",
        "events",
        "visibility",
        "visibility_version",
    )
    yield post(INTEGRATIONS + "/hooks/{hook_id}/remove", "owner")
    yield page(INTEGRATIONS + "/deliveries", "owner", "status", "hook")
    yield get(DELIVERY, "owner")
    yield post(DELIVERY + "/retry", "owner", "attempt")
    yield get(INTEGRATIONS + "/contribution-policy", "member")
    yield post(INTEGRATIONS + "/contribution-policy", "owner", "version", "mode")
    yield page(INTEGRATIONS + "/contributions", "member", "state")
    yield post(
        INTEGRATIONS + "/contributions",
        "collaborate",
        "kind",
        "tool",
        "title",
        "body",
        "version",
        "visibility",
        "visibility_version",
        "base",
        "head",
        "base_oid",
        "head_oid",
    )
    yield get(CONTRIBUTION, "collaborate")
    yield post(CONTRIBUTION + "/decide", "collaborate", "decision")
    yield get(ISSUE + "/automation", "read")
    yield get(PULL + "/automation", "read")
    yield get(REPO + "/advice-policy", "member")
    yield post(REPO + "/advice-policy", "owner", "version", "routes")
    yield get(PULL + "/advice-preview", "collaborate", *advice.INPUTS, client=False)
    yield page(PULL + "/advice", "member", size=25)
    yield post(
        PULL + "/advice", "collaborate", *advice.INPUTS, "actor", "visibility_version", "body"
    )


CATALOG = {
    "version": 1,
    "base": "/api/v1",
    "limits": {
        "json_bytes": JSON_LIMIT,
        "upload_bytes": UPLOAD_LIMIT,
        "git_bytes": GIT_LIMIT,
        "list": LIST_LIMIT,
    },
    "operations": sorted(operations(), key=lambda row: (row["path"], row["method"])),
}


@endpoint("GET", anonymous=True)
def schema(request):
    fields(request)
    if request.body:
        raise invalid()
    return CATALOG
