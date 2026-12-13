# Identity, visibility and hosting

Keep repositories private by default. Opening an account or adding a team
never publishes existing work. A guest can read a deliberately public
project and clone it. Public visibility makes all reachable Git branches
and history, issues and reviews readable. Explain those consequences
before publishing. Making a repository private stops future access and
cannot undo a clone.

## Operator checklist

Keep the default loopback listener for a local installation. Public means
anyone who can reach that installation can read the repository. Changing
visibility leaves the listener and proxy configuration alone.

For remote access, configure a TLS proxy on the same trusted host. Choose
one DNS name and port. Set the same origin in the server environment and
in each CLI shell before sending credentials. For example, if the proxy
serves `https://git.example.org:8443`, use

```bash
unset GIT_PLATFORM_URL
export GIT_PLATFORM_HTTPS_ORIGIN=https://git.example.org:8443
```

Keep the upstream on 127.0.0.1. Forward the original Host including any
non-default port. Reject plaintext remote requests and keep the upstream
inaccessible to untrusted clients. Preserve the request body for Git
pushes. A proxy body limit below 64 MiB can reject a push the application
would accept. Avoid caching repository responses or logging credentials.

Before opening access, run `backend/.venv/bin/python -B tests/https_origin.py`
from the checkout root after setup. The test uses Nginx and OpenSSL on
loopback. It generates its own certificate and exercises a private push,
anonymous clone after publication, cookie flags and rejection of an
incorrect Host. It leaves system trust alone. Check your own proxy and
certificate separately.

For routine automation, issue a token from Account for one repository.
Choose read for fetches. A write token follows the user's current role.
After a lost creation response, find the issuance ID in Account, revoke
that token and issue another. The original value cannot be displayed again.

If a user loses access to both their password and recovery code, verify
their identity before replacing the code. Run
`uv run --locked python manage.py issue_recovery USER` from backend with
the installation's data directory. Pass the one-time code to the account
holder privately. Completing recovery signs them out everywhere and
revokes all their tokens. They must sign in again and replace any tokens
used by Git or automation.

## Access decisions

Treat session, bearer, Git Basic and anonymous requests as distinct
principals. Explicit invalid credentials always fail. Effective rights
are the union of ownership and the strongest current individual or team
role, restricted by any token scope. Guest access is limited to public
reads. An authenticated visitor can also request access, star and fork
public projects. The [community setting](community.md#participation)
can grant specific discussion and fork submission rights. Never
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

## Stage 2 interface

Extend the [local API](contract.md) and [collaboration rules](collaboration.md).
For Stage 2 this contract supersedes their anonymous-access restrictions,
operator-only grant management, loopback-only client origin and original
Repo fields. Keep the old commands, membership list and private defaults.
Add 403 invalid_password for session password confirmation failures and
429 rate_limited with Retry-After in whole seconds. Both use {code,detail}.

Write requests use string fields. Use the same UUID receipts for new
mutations except recovery and credential operations returning or taking
secrets. Revocation also requires the password and skips receipts. No
automatic retry for secrets. Show a safe recovery action for
a lost response. All lists use the items envelope and existing list limit
unless paged below. Enforce bounds on writes so management stays available.
Use existing 400 invalid_input, 401, 403 forbidden, 404 not_found within
scope and 409 request_id_conflict codes. An unauthorized admin request
to a hidden repository must not reveal it.

### Effective permissions

| Principal | Role returned by Repo | Allowed changes |
| --- | --- | --- |
| Anonymous | visitor on public repos | None |
| Signed-in nonmember | visitor on public repos | Request access, star, fork and participate when the owner allows outside contributions |
| Session or account token | Current member role | Existing role permissions, owner settings for owners |
| Read token | reader in its one repo | None, including inbox changes |
| Write token | writer for owners and writers, reader after a downgrade | Current role's collaboration permissions, push for writers, own inbox state for that repo |

The read token cap overrides the reader role's normal permission to
comment. Scoped tokens never manage settings or request access. They
can read only their current membership in /repos and notifications, and
only that project in /explore if public. On lost membership these lists
are empty. A direct lookup beyond scope returns 404 repository_not_found.
Filter before pagination. A member losing access to a public project
can still read it as a visitor with an unrestricted account. Hide past
notifications for the project and remove member controls and drafts on
the next refresh. Check authorization again on writes and retries.

Use 401 auth_required when login is missing, 401 invalid_credentials
for explicit bad credentials, and 403 forbidden when signed in without
the required capability on a visible resource. An anonymous private link
offers sign-in without confirming its existence. On 403 forbidden refresh
membership, including when a visible repository became public read-only.
Keep the existing distinction between csrf_failed and forbidden.

Every Repo includes four booleans from the same access decision used
for enforcement. Both clients use these fields and show effective access.

- can_collaborate permits reader actions such as filing an issue and
  commenting. The narrow fork author exception allows eligible visitors
  to discuss their own fork PR and change the state of threads they
  started there. Read tokens cannot change thread state.
- can_push permits writer actions, including same-repository PR creation
  and issue triage. Fork submission uses can_propose separately.
- can_administer permits owner settings. Never infer it from a username.
- can_request_access permits a signed-in unrestricted visitor to request
  access, including repeating a pending request. It is false when signed
  out. A pending request does not confer membership.

### Authorization during a request

Carry the authenticated credential identity through each operation.
Revalidate the active account, current token or session, membership,
scope and required capability together inside each SQL mutation or
receipt lookup transaction. This includes early PR and comment replays,
validation-error rechecks, and the final transaction after Git work.
Keep Git outside the SQL writer lock. Check Git discovery and RPC
independently at admission. A later revocation blocks subsequent calls
and need not terminate an admitted transfer. For inbox changes check
active credentials first, then recipient and scoped membership before
checking write permission and replay. An inaccessible row still returns
404 not_found. A read token on a visible row gets 403 forbidden.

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
  Check the specific participation rules for visitor actions.
- Git allows anonymous public upload-pack discovery and fetch. Private or
  missing remotes still challenge unauthenticated requests. Receive-pack
  still requires an authenticated writer. Challenge anonymous pushes
  with 401 even on public repositories. No static object serving.
- POST R/visibility {visibility,confirm,request_id} is owner-only. Require
  the exact owner/name as confirm for either transition. Return {ok:true}.
  Show both current and intended visibility before submission. Invalidate
  any cached repository views after role or visibility changes. Old public
  clones cannot be recalled. Test a public to private transition while
  an anonymous user is looking at a thread.

### Roles and teams

- Owner-only GET R/access returns {members,teams,requests,next}. Members are
  {user,role} for direct grants. Teams are {name,role,members:string[]}.
  Requests are {user,created_at}. Sort by user, team name and requester
  respectively, with team members sorted by ascending username. Teams
  are named groups of local accounts scoped to one
  repository. Use existing slug syntax for accounts and teams. The owner
  cannot be assigned or removed. Team grants are independent of individual
  grants. Readers and writers keep their established permissions.
  Limit direct grants, pending requests, teams and total team memberships
  to 1,000 each per repository. Reject increases beyond a limit with 413.
  Allow reducing and updating larger sets of pre-upgrade direct grants.
  Page direct grants only, up to 1,000 per response, with optional after
  (an exclusive username). Return the last username as next only when
  more remain, otherwise null. Teams and requests stay complete on every
  page. Validate after as a slug. Show remaining pages in Settings.
- POST R/access {user,role,request_id} sets a direct reader/writer grant
  or removes it with role none. POST R/teams {name,role,request_id}
  creates or updates a team, or removes it and its memberships with none.
  POST R/teams/members {name,user,action,request_id} adds or removes one
  member using add or remove. Return {ok:true} on these owner-only writes.
  Adding or removing the owner through either path gives 400 invalid_input.
  Keep operator grant and revoke working through the same direct grant rule.
- POST R/requests {request_id} lets a signed-in visitor request a reader
  grant on a public repository. Allow one pending request per user and
  repository. POST R/requests/decision {user,decision,request_id} lets the
  owner approve or deny, atomically removing the request and granting reader
  on approval without downgrading stronger access. Return {ok:true}.
  Owners can still grant private access by exact account name.
  A member or scoped credential requesting access on a visible repo
  gets 403 forbidden even on replay after approval. Preserve 404
  repository_not_found outside authenticated visibility.
  Repeated requests while pending succeed without another event. Keep
  pending requests for owner review after unpublishing. Decide only on
  an existing request. Approval creates at least a direct reader grant.
  Return 404 not_found for unknown accounts, missing requests or unknown
  teams on member changes. Reject attempts to assign the owner, an
  incorrect publication confirmation or invalid fields with 400 invalid_input.
  Removing an absent grant, team or membership succeeds without an event.
- GET R/audit is owner-only, newest first, optional before, 50 items and
  next as above. Each event is {id,actor,action,subject,created_at}. Record
  actual visibility, membership, team, request and decision changes in the
  same transaction, including operator changes with actor null. Use short
  plain text for action and subject identifying the target and new value.
  Actor is a username or null. Action and subject are nonblank strings
  of 1–200 Unicode code points without NUL or unpaired surrogates.
  Clients display these strings literally and never branch on their text.
  No tokens, request bodies or credentials. Do not expose audit to guests.

### Accounts and recovery

For the three account POSTs require a session and CSRF. A valid bearer
credential gives 403 forbidden, even if an account token. Explicit invalid
credentials still give 401 invalid_credentials. Check the request shape
and types, reserve a throttle slot and verify the password before any
target lookup or business validation. For a wrong password always return
403 invalid_password, regardless of the target. Recheck session validity
inside the mutation. Return 200 on successful account and recovery calls.

- GET /account/tokens lists one's own active tokens newest ID first as
  {id,repo_id,scope,issuance_id}. Use the inbox envelope with optional
  before and 50 items per page. Legacy tokens have null repo_id and
  issuance_id and scope account. Include a person's active tokens even
  after repository access ends. They can revoke them without membership.
  Account offers Newest and Older. Show an unavailable repository by
  number only. Do not disclose its name through credential metadata.
  Only an unrestricted principal can list metadata. POST /account/tokens
  {repo_id,scope,password,issuance_id} requires session and password. Require current
  membership and read or write (writer/owner) scope. Return token metadata
  plus token exactly once. POST /account/tokens/{id}/revoke {password}
  needs session and password, revokes one's own token, returns {ok:true}.
  Reject the use of scoped credentials on account-wide actions including
  creating a repository, team administration and issuing another token.
  Scope-filter personal lists even for authenticated public reads. A token
  with revoked membership loses access to its target, even if public.
  Use a decimal string for repo_id on input and a number on output.
  After password verification reject malformed IDs, issuance UUIDs or
  scopes with 400 invalid_input. Missing or private nonmember repositories
  give 404 repository_not_found. A visitor requesting either scope or a
  reader requesting write gets 403 forbidden. Then check issuance reuse
  before the active-token cap, which gives 413 limit_exceeded. Display
  repository errors inline on Account and refresh the repository choices.
  Unknown and other users' token IDs return 404 not_found. Cap new active
  credentials at 1,000 per account, including operator issuance. Allow
  listing and revocation on installations already above the cap.
  Generate a nonsecret UUID issuance_id on the client for each new
  issuance. Display this ID before submission and retain it on a lost
  response so a user can match the exact token across metadata pages.
  Reserve each ID once per account in SQL, even after revocation or
  recovery. Reuse gives 409 request_id_conflict without another secret.
  Keep only the nonsecret identifier for spent issuances. This is separate
  from request_id receipts. Never store a password or token in a receipt.
- POST /account/recovery {password} with a session replaces the recovery
  code and returns {code} once. POST /recover {username,code,password}
  with CSRF consumes the code, sets a new password, invalidates prior
  sessions and revokes tokens atomically. Require the new password to be
  12–256 code points and nonblank. Validate this before checking or
  consuming the code. Return 400 invalid_input for a bad new password.
  Existing login passwords remain valid. Reject Authorization on /recover
  with 403 forbidden for valid tokens and 401 invalid_credentials otherwise.
  Return {ok:true}. Never create a session on recovery.
  Use generic invalid_credentials for failed verification. Only store a
  high-entropy code digest. Allow an operator to issue a replacement code
  to stdout via management command issue_recovery USER. Bound repeated
  failed login and recovery attempts, with explicit 429 rate_limited and
  Retry-After. Avoid username enumeration and unbounded per-key storage.
  A wrong password on a session-confirmed operation gives 403
  invalid_password and does not sign out the user. Include these failures
  in throttling. For a lost response, inspect token metadata and revoke
  the unseen token, replace the recovery code, or try the new password
  after recovery. Keep all secret values out of client error messages.

Use 4,096 SQLite buckets selected by HMAC-SHA256 of the username with
the installation secret. Login, recovery and password confirmation share
the same limit. Count failed checks for known and unknown names alike.
Reserve a slot atomically before verification and release that slot on
success in the same window. Commit failed counts even when the operation
returns an error. After five failures or outstanding checks in a fixed
60-second window, reject further checks until that window ends. Return
the remaining seconds rounded up, at least one. Blocked retries do not
extend the window. An attacker can temporarily delay a known user's
login, and names sharing a bucket may delay one another. A proxy address
cannot distinguish clients. Never derive identity from forwarding headers.

### Restoring access after a rollback

Apply the [offline restore steps](../README.md#verification-and-recovery)
before allowing new traffic. A snapshot also restores prior visibility,
teams, pending requests and recovery codes if that version supported them.
Reconcile those settings against changes since the backup. Replace each
affected recovery code with `issue_recovery USER` on versions that have
the command. Earlier releases have no recovery codes. Reapply token
revocation and change the password on either version. Test the old
credentials against the restored copy before reopening it.

### Origin and clients

Use the existing loopback default. Optionally set GIT_PLATFORM_HTTPS_ORIGIN
to one exact https://HOST[:PORT] with no userinfo, path, query or fragment.
Use ASCII DNS names including localhost. Each label is 1–63 alphanumeric
or hyphen characters with no edge hyphens. Limit the host to 253 characters.
Reject IP literals, purely numeric dotted hosts, trailing dots, a trailing
slash, whitespace and empty components. The optional port is a decimal
integer from 1 to 65535 without leading zeroes. Accept explicit :443.
Only allow the configured host and port in this mode. Use
the configured origin for links, cookies, CSRF and origin checks. Serve
on loopback behind a TLS reverse proxy that forwards the original Host.
Never trust user-supplied forwarding headers. Refuse insecure remote HTTP.
The operator must restrict upstream access to the trusted local machine.
The proxy terminates TLS and rejects plaintext remote requests. In this
mode the application treats the configured host as HTTPS, even on the
loopback hop. Normalize DNS names to lowercase and omit the default
port 443 in links and origin checks. Accept the equivalent Host with
or without :443 in default-port mode. Require the exact configured port
otherwise. Set Secure on both session and CSRF cookies in HTTPS mode.
Test default port normalization and an explicit non-default TLS port.

The CLI opts in with GIT_PLATFORM_HTTPS_ORIGIN using the same grammar.
Setting both variables or putting HTTPS in GIT_PLATFORM_URL gives a
usage error (exit 2). Use Python's
ssl.create_default_context() with hostname and certificate verification.
Refuse redirects. For local tests supply the temporary CA to the CLI via
SSL_CERT_FILE and to Git via GIT_SSL_CAINFO. Never disable verification.

Keep the default sign-in page and add Explore and recovery links. Support
direct public pages in a signed-out tab and local login return paths.
Use /explore, /account, /recover and /repos/{id}/settings. Hide all private
write controls from visitors except the access request action for signed-in
visitors. Use real buttons, keyboard-operable confirmation, no navigation
with secrets in the URL and manual copy for a one-time value. Show effective
role, direct and inherited grants, and explain why access may remain after
a direct revocation. Preserve narrow layouts and existing protected routes.

Signed-out visitors go from / to /login. They can open /login, /recover
and /explore. Signed-in users visiting /recover go to /account. For /new,
/account and /notifications send signed-out visitors to /login?next=
with the encoded pathname and query. Explicit sign-out goes to /login
without a return target. Accept next only for recognized local routes
with a single leading slash. Reject external origins, backslashes, control
characters, /login and /recover. Fall back to / on invalid input.

For a direct repository link check GET R even when signed out. A 401
auth_required on a repository read clears its content, drafts, attempts
and cached search excerpts even for guests. Offer neutral sign-in with
the same return target. Preserve invalid_credentials on login and recovery.
Scope the repository-unavailable screen to repository routes. Unmount
retained views on access loss. Withhold write controls during failed or
pending permission refreshes, without discarding an authorized draft on
a transient error. On confirmed loss of membership clear member drafts
and attempts even if visitor reads still succeed. Recheck Repo on explicit
refresh so a successful public read cannot conceal a membership change.

CLI global --anonymous ignores GIT_PLATFORM_TOKEN and omits Authorization
only for explore, repo show, branches, tree, blob, search, issue list,
issue show, pr list, pr show, pr files, pr patch, pr issues and pr threads.
Reject other combinations locally. Preserve API codes without a token.
Human repository rows show ID, owner/name, visibility, role and clone URL
in that order. Distinguish a read-only token from a commenting reader.
Keep old commands
requiring a token otherwise. Add these commands
with the same human and JSON conventions. Use --request-id for receipt
writes. Secret changes stay with the CSRF-protected account page or the
local operator so a bearer token alone cannot create credentials.

- explore [--before ID], repo show R, repo visibility R private|public --confirm OWNER/NAME
- access list R [--after USER], access set R USER reader|writer|none, access request R,
  access decide R USER approve|deny, access audit R [--before ID]
- team set R NAME reader|writer|none, team member R NAME USER add|remove
- auth tokens [--before ID]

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
