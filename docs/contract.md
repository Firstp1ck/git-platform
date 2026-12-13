# Local hosting contract

This document describes the base hosting and review API. The
[identity contract](identity.md#stage-2-interface) takes precedence for
anonymous access, grant management, HTTPS and repository fields. The
[collaboration contract](collaboration.md) adds private issue tracking,
inline threads, search and notifications under the same prefix.
The [tooling contract](tooling.md#api-access-from-scripts) covers the
public schema, bearer identity and optional paging and field selection
on the repository, issue and pull request lists. The original list
shapes and ordering below apply when no query parameters are supplied.
The [community contract](community.md) adds repository discussions and
a separate submission route for PRs from direct forks. In those PRs,
`head` is a display label. Use the `fork` metadata on the detail response
to identify the submitted revision.

The server listens on http://127.0.0.1:8000. Serve the built frontend for
non-API web routes including reloads. Use JSON under /api/v1 with no trailing
slash. All paths below except the Git remote are relative to that prefix.
IDs and numbers are positive integers. Commit IDs are full hex strings.
All dates are UTC ISO 8601 strings. Usernames and repository names are
lowercase ASCII slugs, 1 to 64 characters, starting with a letter or digit,
then letters, digits, underscores or hyphens.
Use the integer repository ID in API, CLI and web routes. The repository
list supplies IDs alongside owner and name. A direct link needs only the ID.
Only Git remotes use owner/name as the lookup key. See [example responses](fixtures/responses.json).

## Bounds for the local release

- Allow 200 characters in a title and 16,000 in a description or comment,
  counted as Unicode code points. Require nonblank titles and comments.
  Reject invalid fields with 400. Allow an empty description.
- Return at most 1,000 items per list, including embedded comments, and
  500 changed paths per comparison. Exceeding either returns 413 limit_exceeded
  with no partial list. Prevent writes that would make a discussion unreadable.
- Limit each blob or patch preview to 512 KiB. Return 200 with kind too_large
  and null text beyond that limit. Use 413 for oversized requests. Allow
  1 MiB JSON bodies and 64 MiB Git requests and responses. Allow up to
  1 MiB extra on the wire for HTTP chunk framing. A transport-level
  rejection may be plain text. The CLI and browser must handle non-JSON errors.

## Identity and errors

- GET /session returns {user: string|null, csrf: string}. POST /login with
  {username,password} and POST /logout with {} return the same shape, with
  the current CSRF token. Use X-CSRFToken on all session writes including
  login. Only the session and login routes allow anonymous access.
- CLI uses Authorization: Bearer with a token from GIT_PLATFORM_TOKEN.
  Git uses Basic with the matching username and token as password. Both
  use the same operator-issued token. The CLI defaults to the local origin
  and refuses remote hosts or redirects that could forward credentials.
- Owner and writer can push, create PRs, read and comment. A reader can
  read and comment. The creator is the immutable owner. Only an operator
  manages writer and reader grants. Nonmembers get 404 repository_not_found
  on private resources. Missing or invalid authentication gives 401,
  insufficient role 403. Git challenges missing credentials with Basic.
- Errors use {code,detail}. Validation uses 400, conflicts 409, size limits
  413 and temporary failures 503. A stale comparison returns 409 with
  code revision_changed. Enforce the documented limits. Never present
  a truncated list or patch as complete.
- After checking access, return 409 comparison_unavailable for a missing
  comparison branch or lost common ancestor on an existing PR. Keep the
  discussion readable. Treat 401 and 404 repository_not_found as loss of
  access. Distinguish missing resources inside a readable repo with a
  different code, such as path_not_found.

Use the following JSON codes for API failures, including CSRF rejection.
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

- GET /repos returns {items: Repo[]}. POST /repos {name} returns Repo.
  GET /repos/{id} returns Repo. Repo is {id,owner,name,role,clone_url}
  with role owner, writer or reader. Remote /git/{owner}/{name}.git.
  The signed-in user owns new repositories. Only that owner can resume a
  pending creation by repeating the request. An existing ready name in
  their namespace returns 409 repo_exists.
  Initialize HEAD to main. If main is missing, show the first available
  branch in the browser. Explain explicit branch selection for Git clones.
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

- GET /pulls returns {items: Pull[]}. POST /pulls with
  {base,head,title,body,request_id} returns Pull. Pull is
  {number,base,head,title,body,author,created_at}. Base and head are distinct
  branch names in this repository. Require a common ancestor and changes.
- GET /pulls/{number} returns Pull plus {comments: Comment[]}, oldest first.
  Keep discussion readable when a branch is gone.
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

Resolve both branch tips once per comparison operation and use the captured
object IDs for all subsequent Git reads. On an existing PR, missing branches
or ancestry give comparison_unavailable on files, patches and new comments.
If the comparison exists but either supplied tip moved, patches and new
comments return revision_changed before path lookup. For comments check access, then
replay, then compare the displayed IDs with the resolved tips. That check
is the acceptance point. A push after it may make the saved comment historical
even before the SQL commit. Always return the IDs actually reviewed.

## Operator and CLI

Provide management commands for user creation, token issue/revocation
and grant/revoke. Never pass a password or token as a command argument.
Document commands and limits. The CLI supports repo list/create, branches,
tree, blob, PR list/create/show/files/patch/comment, explicit revision inputs,
JSON output, a visible request ID for uncertain writes and nonzero errors.
Use GIT_PLATFORM_URL for a loopback HTTP origin override, --json for JSON,
--request-id to replay a PR or comment, and --base-oid and --head-oid to
select the displayed revision for a patch or comment.
Keep web and CLI operations on this one contract. A schema and pagination
can follow once the first implementation establishes the resource shapes.
