# Local hosting contract

The server listens on http://127.0.0.1:8000. Serve the built frontend for
non-API web routes including reloads. Use JSON under /api/v1 with no trailing
slash. All paths below except the Git remote are relative to that prefix.
IDs and numbers are positive integers. Commit IDs are full hex strings.
All dates are UTC ISO 8601 strings. Usernames and repository names are
lowercase ASCII slugs, 1 to 64 characters, starting with a letter or digit,
then letters, digits, underscores or hyphens.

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
  read and comment. Only an operator manages grants. Nonmembers get 404
  on private resources. Missing or invalid authentication gives 401,
  insufficient role 403. Git challenges missing credentials with Basic.
- Errors use {code,detail}. Validation uses 400, conflicts 409, size limits
  413 and temporary failures 503. A stale comparison returns 409 with
  code revision_changed. Use explicit limits for this release. Never present
  a truncated list or patch as complete.

## Repositories and Git

- GET /repos returns {items: Repo[]}. POST /repos {name} returns Repo.
  GET /repos/{id} returns Repo. Repo is {id,owner,name,role,clone_url}
  with role owner, writer or reader. Remote /git/{owner}/{name}.git.
- Under /repos/{id}, GET /branches returns {items: [{name,oid}]}.
  GET /tree?ref=&path= returns {oid,items: [{name,kind}]} with kind
  tree, blob or unsupported. The root path is empty. GET /blob?ref=&path=
  returns {oid,kind,text} with kind text, binary or too_large and text
  nullable. oid is the resolved branch tip. Use URL-encoded branch names
  and repository-relative paths, never filesystem paths.

## Review

All routes below are under /repos/{id}. Use a fresh client-generated
request_id UUID for each intended PR or comment. Persist it with the write.
A retry by the same author with identical payload and target returns the
saved resource. A different payload for the same key within that operation
returns 409. Enforce uniqueness in SQL. Clients retain the key for retry.

- GET /pulls returns {items: Pull[]}. POST /pulls with
  {base,head,title,body,request_id} returns Pull. Pull is
  {number,base,head,title,body,author,created_at}. Base and head are distinct
  branch names in this repository. Require a common ancestor and changes.
- GET /pulls/{number} returns Pull plus {comments: Comment[]}, oldest first.
  Keep discussion readable when a branch is gone.
- GET /pulls/{number}/files returns {revision,files: string[]}. Revision is
  {base_oid,head_oid,merge_base_oid}. Disable rename detection for the
  file list and patch. A moved file appears as deletion and addition.
- GET /pulls/{number}/patch?path=&base_oid=&head_oid= returns
  {kind,text} using the blob kinds. Compare merge base to head. Require
  the requested path to be in the comparison. Mark unsupported files and
  oversized patches explicitly.
- POST /pulls/{number}/comments with {body,base_oid,head_oid,request_id}
  returns Comment {id,author,body,base_oid,head_oid,created_at}. Reject
  an unseen submission if either displayed tip changed. Show earlier
  comments with their original revision. No inline anchors in this release.

## Operator and CLI

Provide management commands for user creation, token issue/revocation
and grant/revoke. Never pass a password or token as a command argument.
Document commands and limits. The CLI supports repo list/create, branches,
tree, blob, PR list/create/show/files/patch/comment, explicit revision inputs,
JSON output, a visible request ID for uncertain writes and nonzero errors.
Keep web and CLI operations on this one contract. A schema and pagination
can follow once the first implementation establishes the resource shapes.
