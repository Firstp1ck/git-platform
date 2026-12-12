# Identity, visibility and hosting

Keep repositories private by default. Opening an account or adding a team
never publishes existing work. A guest can read a deliberately public
project and clone it. Public visibility makes all reachable Git branches
and history, issues and reviews readable. Explain those consequences
before publishing. Making a repository private stops future access and
cannot undo a clone.

## Access decisions

Treat session, bearer, Git Basic and anonymous requests as distinct
principals. Explicit invalid credentials always fail. Effective rights
are the union of ownership and the strongest current individual or team
role, restricted by any token scope. Guest access is limited to public
reads. An authenticated visitor with no grant can use only the same
read operations plus personal actions such as requesting access. Never
turn public access into a reader grant. Protect owner settings with an
unrestricted credential or session. Account security changes require
a session and password confirmation. Refresh permissions after changes
and before replay, even for indirect resources, search and inbox.

Keep the existing user token valid until revoked. New scoped credentials
belong to one repository with read or write access. Read means GET and
upload-pack only. Write adds the user's permitted collaboration and push
operations. Neither grants account, administrative or publication access.
Filter any lists and nested links to the credential's allowed resources.
Only return a credential at creation. Do not place it in logs, URLs,
browser storage, receipts or process arguments. Support explicit revocation,
single-use recovery and session invalidation with the same constraints.

## Presentation

Keep repository links based on stable IDs. Make public links work in a
signed-out tab. Returning from sign-in should keep the requested local
page. Show role, visibility and relevant actions from the server. Keep
the existing repository chooser for signed-in work and add Explore for
public discovery. Use an explicit confirmation that identifies the target
when changing visibility. Separate personal account security from
repository settings and installation recovery.

## Stage 2 interface for review

Extend the [local API](contract.md) and [collaboration rules](collaboration.md).
Write requests use string fields. Use the same UUID receipts for new
mutations except recovery and credential operations returning or taking
secrets. No automatic retry for secrets. Show a safe recovery action for
a lost response. All lists use the items envelope and existing list limit
unless paged below. Enforce bounds on writes so management stays available.
Use existing 400 invalid_input, 401, 403 forbidden, 404 not_found within
scope and 409 request_id_conflict codes. An unauthorized admin request
to a hidden repository must not reveal it.

### Publication

- Add visibility (private or public) to Repo. Add visitor to effective
  roles for unsigned and signed-in nonmembers on public resources. Preserve
  the existing authenticated GET /repos list as memberships only. Use
  GET /explore for public projects, newest ID first. Use optional before
  and the same 50-item pagination and next semantics as the inbox.
- GET R and existing GETs for branches, tree, blob, issues, search, PRs,
  comments through details, linked issues and threads work as visitor
  on public repositories. Personal feeds, credentials, settings and audit
  details are never public. Preserve the 401 response for anonymous reads
  of private or missing repositories, 404 for signed-in nonmembers.
  Public status does not add a repository to anyone's personal inbox.
  Visitor writes require login and a grant, apart from access requests.
- Git allows anonymous public upload-pack discovery and fetch. Private or
  missing remotes still challenge unauthenticated requests. Receive-pack
  still requires an authenticated writer. No static object serving.
- POST R/visibility {visibility,confirm,request_id} is owner-only. Require
  the exact owner/name as confirm for either transition. Return {ok:true}.
  Show both current and intended visibility before submission. Invalidate
  any cached repository views after role or visibility changes. Old public
  clones cannot be recalled. Test a public to private transition while
  an anonymous user is looking at a thread.

### Roles and teams

- Owner-only GET R/access returns {members,teams,requests}. Members are
  {user,role} for direct grants. Teams are {name,role,members:string[]}.
  Requests are {user,created_at}. Sort by user, team name and requester
  respectively. Teams are named groups of local accounts scoped to one
  repository. Use existing slug syntax for accounts and teams. The owner
  cannot be assigned or removed. Team grants are independent of individual
  grants. Readers and writers keep their established permissions.
- POST R/access {user,role,request_id} sets a direct reader/writer grant
  or removes it with role none. POST R/teams {name,role,request_id}
  creates or updates a team, or removes it and its memberships with none.
  POST R/teams/members {name,user,action,request_id} adds or removes one
  member using add or remove. Return {ok:true} on these owner-only writes.
  Keep operator grant and revoke working through the same direct grant rule.
- POST R/requests {request_id} lets a signed-in visitor request a reader
  grant on a public repository. Allow one pending request per user and
  repository. POST R/requests/decision {user,decision,request_id} lets the
  owner approve or deny, atomically removing the request and granting reader
  on approval without downgrading stronger access. Return {ok:true}.
  Owners can still grant private access by exact account name.
- GET R/audit is owner-only, newest first, optional before, 50 items and
  next as above. Each event is {id,actor,action,subject,created_at}. Record
  actual visibility, membership, team, request and decision changes in the
  same transaction, including operator changes with actor null. Use short
  plain text for action and subject identifying the target and new value.
  No tokens, request bodies or credentials. Do not expose audit to guests.

### Accounts and recovery

- GET /account/tokens lists one's own active tokens newest ID first as
  {id,repo_id,scope}. Legacy tokens have null repo_id and scope account.
  Only an unrestricted principal can list metadata. POST /account/tokens
  {repo_id,scope,password} requires session and password. Require current
  membership and read or write (writer/owner) scope. Return token metadata
  plus token exactly once. POST /account/tokens/{id}/revoke {password}
  needs session and password, revokes one's own token, returns {ok:true}.
  Reject the use of scoped credentials on account-wide actions including
  creating a repository, team administration and issuing another token.
  Scope-filter personal lists even for authenticated public reads. A token
  with revoked membership loses access to its target, even if public.
- POST /account/recovery {password} with a session replaces the recovery
  code and returns {code} once. POST /recover {username,code,password}
  with CSRF consumes the code, sets a new password, invalidates prior
  sessions and revokes tokens atomically. Require the new password to be
  12–256 characters. Return {ok:true}. Never create a session on recovery.
  Use generic invalid_credentials for failed verification. Only store a
  high-entropy code digest. Allow an operator to issue a replacement code
  to stdout via management command issue_recovery USER. Bound repeated
  failed login and recovery attempts, with explicit 429 rate_limited and
  Retry-After. Avoid username enumeration and unbounded per-key storage.

### Origin and clients

Use the existing loopback default. Optionally set GIT_PLATFORM_HTTPS_ORIGIN
to one exact https://HOST[:PORT] with no userinfo, path, query or fragment.
Host is a DNS name. Only allow configured host and port in this mode. Use
the configured origin for links, cookies, CSRF and origin checks. Serve
on loopback behind a TLS reverse proxy that forwards the original Host.
Never trust user-supplied forwarding headers. Refuse insecure remote HTTP.
The CLI requires explicit opt-in to the same HTTPS setting, validates TLS,
does not combine it with GIT_PLATFORM_URL and never follows redirects.
Exercise with an ephemeral test certificate and local proxy only.

Keep the default sign-in page and add Explore and recovery links. Support
direct public pages in a signed-out tab and local login return paths.
Use /explore, /account, /recover and /repos/{id}/settings. Hide all private
write controls from visitors except the access request action for signed-in
visitors. Use real buttons, keyboard-operable confirmation, no navigation
with secrets in the URL and manual copy for a one-time value. Show effective
role, direct and inherited grants, and explain why access may remain after
a direct revocation. Preserve narrow layouts and existing protected routes.

CLI global --anonymous omits Authorization only on read commands for public
data. Keep old commands requiring a token otherwise. Add these commands
with the same human and JSON conventions. Use --request-id for receipt
writes. Secret changes stay with the CSRF-protected account page or the
local operator so a bearer token alone cannot create credentials.

- explore [--before ID], repo show R, repo visibility R private|public --confirm OWNER/NAME
- access list R, access set R USER reader|writer|none, access request R,
  access decide R USER approve|deny, access audit R [--before ID]
- team set R NAME reader|writer|none, team member R NAME USER add|remove
- auth tokens

### Verification

Upgrade existing installations with every repo still private. Verify
anonymous discovery, clone and denial after unpublishing, invalid explicit
credentials, reader and writer intersections, role downgrade and access
through a second team, operator audit, recovery replay and session loss.
Check direct links, paged results, current access on replay and old token
compatibility. Exercise host validation and HTTPS through a disposable
proxy. A successful local test never authorizes public deployment.

Use the [response examples](fixtures/identity.json) for both clients.
For example, Alex has a direct reader grant and also belongs to the
maintainers team with writer access. Removing the direct grant leaves
Alex a writer. Removing Alex from that team as well ends membership.
A read token cannot push at any point. Changing a public repository to
private must also hide it from a visitor who knows the existing ID.
