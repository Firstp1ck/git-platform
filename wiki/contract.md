# Repository and review API

Start with `GET /api/v1/schema` to find the available operations, access
requirements, request fields and paging rules. You can read the catalog
without signing in. The [scripting guide](tooling.md#api-access-from-scripts)
shows how to use it with `gp`.

The default local address is `http://127.0.0.1:8000`. For remote access,
[configure HTTPS](identity.md#operator-checklist). The server also serves
the web client on the same origin. The JSON routes below are relative
to `/api/v1` and have no trailing slash. Git remotes use `/git/`.
IDs and numbers are positive integers. Commit IDs are full hex strings.
All dates are UTC ISO 8601 strings. Usernames and repository names are
lowercase ASCII slugs, 1 to 64 characters, starting with a letter or digit,
then letters, digits, underscores or hyphens.
Use the repository ID in API routes, web links and CLI commands. If you
know the owner and name, `GET /resolve/{owner}/{name}` returns the
repository, including its ID and current clone URL. The resolver and Git
both accept [names reserved after a rename](discovery.md#names-and-independent-forks).
See the [response examples](fixtures/responses.json).

## Request and response limits

- Allow 200 characters in a PR title and 16,000 in a PR description or general comment,
  counted as Unicode code points. Require nonblank titles and comments.
  Reject invalid fields with 400. Allow an empty description. [Issues
  and line discussions](collaboration.md#shared-rules) have separate limits.
- Return at most 1,000 items per unpaged list, including embedded comments, and
  500 changed paths per comparison. Exceeding either returns 413 limit_exceeded
  with no partial list. Prevent writes that would make a discussion unreadable.
- Limit each blob or patch preview to 512 KiB. Return 200 with kind too_large
  and null text beyond that limit. Use 413 for oversized requests. Allow
  1 MiB JSON bodies, [16 MiB file uploads](distribution.md) and 64 MiB
  Git requests and responses. Allow up to
  1 MiB extra on the wire for HTTP chunk framing. A transport-level
  rejection may be plain text. The CLI and browser must handle non-JSON errors.

## Identity and errors

- GET /session returns {user: string|null, csrf: string}. POST /login with
  {username,password} and POST /logout with {} return the same shape, with
  the current CSRF token. Use X-CSRFToken on all session writes including
  login. Guests can browse and clone public repositories, including the
  public side of a Hybrid project. A private space requires separate access.
- The CLI sends a bearer token from `GIT_PLATFORM_TOKEN` or a
  [named account](tooling.md#picking-an-account). Git uses HTTP Basic
  with the account name and a token as the password. Use a dedicated
  [space token](hybrid-guide.md#push-and-review-a-private-branch) for private spaces.
- Owners manage direct and team grants. Owners and writers can push
  and open same-repository PRs, subject to branch and publication rules.
  Readers can comment. A read-only token cannot post comments, even
  for a writer. Check [effective permissions](identity.md#access-decisions)
  and the [rules for outside contributors](community.md).
- Missing or invalid credentials on a protected route give 401. Git
  challenges for credentials with Basic. A signed-in user without access
  to a private repository gets 404 repository_not_found. An action that
  requires a stronger role on a visible repository gives 403.
- Errors use {code,detail}. Validation uses 400, conflicts 409, size limits
  413 and temporary failures 503. A stale comparison returns 409 with
  code revision_changed. Enforce the documented limits. Never present
  a truncated list or patch as complete.
- After checking access, return 409 comparison_unavailable for a missing
  comparison branch or lost common ancestor on an existing PR. Keep the
  discussion readable. Treat 401 and 404 repository_not_found as loss of
  access. Distinguish missing resources inside a readable repo with a
  different code, such as path_not_found.

These are common errors. Individual operations can return additional codes.
Authenticate and check repository permissions before looking up private
branches, paths, pull requests or previous submissions.

| Status | Code |
| --- | --- |
| 400 | invalid_input |
| 401 | auth_required or invalid_credentials |
| 403 | csrf_failed or forbidden |
| 404 | repository_not_found, ref_not_found, path_not_found or not_found |
| 409 | repo_exists, request_id_conflict, revision_changed or comparison_unavailable |
| 413 | limit_exceeded |
| 503 | service_unavailable |

## Repositories and Git

Without query parameters, `GET /repos` lists your memberships in ascending
ID order. To request a page or select fields, use `before`, `limit` or
`fields` on the [repository, issue or PR lists](tooling.md#api-access-from-scripts).
Paged responses use descending IDs for repositories and descending local
numbers for issues and PRs. They include `next` and at most 25 items.

- GET /repos returns {items: Repo[]} by default. GET /repos/{id} returns
  one Repo. The full response includes id, owner, name, visibility, role,
  can_collaborate, can_push, can_administer, can_request_access and clone_url.
  Roles are owner, writer, reader and visitor. Use GET /repos/{id}/mode
  to distinguish Hybrid from Public. The ordinary clone URL ends in
  /git/{owner}/{name}.git.
- POST /repos {name} creates a private repository and returns Repo.
  The signed-in user owns new repositories. Only that owner can resume a
  pending creation by repeating the request. An existing ready name in
  their namespace returns 409 repo_exists.
  Initialize HEAD to main. If main is missing, show the first available
  branch in the browser. Explain explicit branch selection for Git clones.
- To choose a mode, [POST /repositories](space-api.md#creating-and-switching)
  with name, mode and request_id. The response contains the repository ID.
- Under /repos/{id}, GET /branches returns {items: [{name,oid}]}.
  GET /tree?ref=&path= returns {oid,items: [{name,kind}]} with kind
  tree, blob or unsupported. The root path is empty. GET /blob?ref=&path=
  returns {oid,kind,text} with kind text, binary, unsupported or too_large and text
  nullable. oid is the resolved branch tip. Use URL-encoded branch names
  and repository-relative paths, never filesystem paths.

## Review

All routes below are under /repos/{id}. Use a fresh client-generated
request_id UUID for each intended PR or comment. Persist it with the write.
A retry by the same author with identical payload and target returns the
saved resource. A different payload for the same key within that operation
or a different target returns 409 request_id_conflict. Enforce uniqueness
on (author, request_id) separately for PRs and comments in SQL. On both
operations, recheck permission first and replay before reading branch tips.
Clients retain the key for retry.

- `GET /pulls` returns `{items: Pull[]}` by default, newest number first.
  Each pull request includes `number`, `base`, `head`, `title`, `body`,
  `author`, `created_at` and `state` (`open`, `closed` or `merged`).
- `POST /pulls` takes `base`, `head`, `title`, `body` and `request_id`.
  Choose two different branches in the same repository with a common
  ancestor and changes to review. The response contains the new pull
  request. A retry returns the original `open` state, so read the PR
  again to see its current state.
- GET /pulls/{number} returns Pull plus {comments: Comment[]}, oldest first.
  For [PRs from forks](community.md), head is a display label. Use the
  additional fork object to identify the published revision. The discussion
  remains readable when a branch is gone.
- GET /pulls/{number}/files returns {revision,files: string[]}. Revision is
  {base_oid,head_oid,merge_base_oid}. Disable rename detection for the
  file list and patch. A moved file appears as deletion and addition.
  If the diff becomes empty after creation, return 200 with files: [] and
  the current revision. Discussion and revision-bound comments still work.
- GET /pulls/{number}/patch?path=&base_oid=&head_oid= returns
  {kind,text} using the blob kinds. Only text has a
  non-null payload. Use git diff --no-color --no-ext-diff --no-textconv
  --no-renames --unified=3 with the two resolved IDs and a literal path.
  Return an uncolored unified Git patch from merge base
  to head, including Git file headers and hunk ranges. Require the requested
  path to be in the comparison. Use [this example](fixtures/change.diff)
  to check that removing old line 2 and adding new line 2 advances each
  gutter independently. Show metadata-only changes even without hunks.
- POST /pulls/{number}/comments with {body,base_oid,head_oid,request_id}
  returns Comment {id,author,body,base_oid,head_oid,created_at}. Reject
  an unseen submission if either displayed tip changed. Show earlier
  comments with their original revision. For inline anchors, use the
  [line discussion endpoints](collaboration.md).

For a same-repository PR, the server resolves both branch tips once per
comparison. For a fork PR, it compares the target branch with the revision
published upstream. A later push to the fork leaves that revision unchanged
until the author publishes an update. The server uses the captured IDs for
all Git reads in that comparison. If a required branch or common ancestor
is missing, files, patches and new comments return comparison_unavailable.
If the comparison exists but either supplied tip moved, patches and new
comments return revision_changed before path lookup. For comments check access, then
replay, then compare the displayed IDs with the resolved tips. That check
is the acceptance point. A push after it may make the saved comment historical
even before the SQL commit. Always return the IDs actually reviewed.

## Operator and CLI

See the [operator guide](../TECHNICAL.md) for account creation, token
revocation and grants. Never pass a password or token as a command argument.
The [CLI guide](../cli/README.md) covers local and HTTPS connections,
JSON output and retries. Use `--request-id` to replay a PR or comment
and `--base-oid` and `--head-oid` to select the reviewed revision.
