# Repository events and declared contributions

A repository owner can send a small set of events to an approved service
and screen automated issues and pull requests before publication. A
contributor can see what happened to a submission without creating a
second one. The [automation design](automation.md) keeps delivery,
[workflow execution](runs.md) and user-initiated review advice separate.

Use the [examples](fixtures/integrations.json) for the web, CLI and API. R means
/api/v1/repos/{id} and I means R/integrations. Follow the existing
[account permissions](identity.md) and [receipt rules](collaboration.md).
All POSTs require a UUID request_id and string fields. Unknown or repeated
fields get 400 invalid_input. Successful writes return 200. Lists with a
cursor use optional exclusive before, newest integer ID first, 50 items
and {items,next}. Return null on the last page. Times are UTC.
Clients classify errors by code. Example detail text may vary.

Check permissions before private lookups, before replay and again inside
the final write transaction. Use repository_not_found for hidden repos,
auth_required for anonymous public visitors on private actions and
forbidden for insufficient privileges. Use not_found for unknown or
inaccessible child records. Only an unrestricted owner can read or edit
delivery settings, inspect delivery history or moderate other people's
submissions. Store one immutable receipt per author and request ID.
A mismatch gets 409 request_id_conflict. For an authorized replay,
return the original response before checking mutable configuration.
Keep ordinary user, package and workflow credentials distinct.

Hooks and contribution-policy reads include the repository's current
visibility and integer visibility_version. Bind both to the confirmation
on a new subscription or submission. Send visibility_version as a
canonical nonnegative decimal string of at most 18 digits, including "0"
for a new repository. Reject longer inputs with 400 invalid_input.
After authorized replay, compare both values during validation and
in the final transaction. A mismatch in either returns 409 visibility_changed,
even after a round trip to the original visibility. Require a new preview,
confirmation and UUID. Preserve the existing Repo response.

## Selecting a destination

Only the operator can configure targets. With GIT_PLATFORM_DESTINATIONS
unset, expose no destinations and perform no sends. Otherwise read an
absolute path to a regular private file owned by the service account
with mode 0600. Reject symlinks. Limit the file to 64 KiB and 32 unique
targets. Reject resolved paths under DATA or WEB_ROOT, including the
bare repositories and paths copied by the backup procedure. Operators
provision signing material separately from the application.

The JSON file has a destinations array. Each record has name, generation,
host, port, address, path and key. Set the optional boolean `deployment_proof`
to `true` for [signed job provenance on deployment POSTs](actions.md#verify-a-deployment-after-the-job-finishes).
The setting participates in the destination revision. Ordinary event deliveries
keep their existing signature format. An optional [extension manifest](extensions.md)
describes the service and limits the events it may receive. The entire
manifest participates in the destination revision. Name uses the workflow name grammar.
Generation is an operator-assigned integer between 1 and 2,147,483,647. Host is a lowercase
ASCII DNS name. Port is 443. Address is a single operator-pinned global
unicast IP. Use a simple absolute path of up to 256 characters containing
only ASCII letters, digits, /, dot, underscore and hyphen. Reject double
slashes and dot segments. Key is a unique random 32-byte signing key in
lowercase hex. Do not serve or log the file, key or address. A destination
name is the operator's human-readable identifier for the recipient.

Connect directly to the pinned address, with the configured hostname for
TLS server name, certificate verification and Host. No DNS lookup, proxy
settings, redirects, cookies, credentials or repository-supplied headers.
Use system trust. Tests inject a loopback socket and disposable CA through
test code only. There is no deployment switch to skip verification or
permit loopback. Validate the whole configuration before use. A malformed
file prevents new subscriptions and sends. Missing or invalid configuration
gets 409 destination_changed on new subscriptions and manual retry requests
for otherwise eligible deliveries. Keep inspection and removal of existing
subscriptions usable. Bind the entire target object as compact sorted-key
UTF-8 JSON prefixed by the ASCII bytes of `gp-destination-v1.`. Use
HMAC-SHA256 keyed by the UTF-8 installation SECRET_KEY (DATA/secret_key).
Return that opaque 64-character lowercase hex binding as revision. Require the exact revision at creation. Any change,
including rotation, requires new owner confirmation. Never redirect a
queued delivery to a replacement target. Operators increase generation
when replacing the recipient or key, changing permissions, rolling back
or re-enabling a service. See [extension rollback](extensions.md#change-disable-or-restore-a-service)
before restoring an earlier configuration.

- GET I/hooks returns {destinations,items,configuration,visibility,visibility_version}. Configuration
  is ready, absent or invalid. Destinations lists {name,generation,origin,revision}
  in name order. Origin is https:// followed by the hostname, without
  a port or trailing slash. Items lists subscriptions
  by ascending ID with {id,name,generation,origin,events,visibility,active,missed,last_missed_at}.
  Retain the approved origin when the operator removes the destination.
  After owner removal, hide the subscription but keep deliveries searchable
  by the old hook ID. Active requires a matching
  configured destination, current visibility generation, active approving
  owner and no removal. Subscription authority belongs to the repository
  after approval and survives owner logout or credential rotation. Each
  item also includes integer missed and nullable last_missed_at for
  overflow. Both start at zero and null respectively.
- POST I/hooks takes {name,generation,origin,revision,events,visibility,visibility_version}. Confirm
  the exact destination name, generation, origin, audience and data
  category. Events is a comma-separated set drawn from issue.opened,
  pull.opened, pull.merged, release.published and run.completed. Require
  at least one, no duplicates, and return sorted arrays. A changed target
  gets 409 destination_changed. After access, replay and input checks,
  check the audience (409 visibility_changed), destination, permitted
  events, duplicate and cap in that order. A current destination that
  disallows any selected event gets 400 invalid_input, including when
  an older client submits the request.
  Return {id}. Permit at most one nonremoved subscription per name in a
  repository, with 409 subscription_exists for a duplicate. Keep old IDs
  reserved. Cap nonremoved subscriptions at 32 per repository, with
  413 limit_exceeded on overflow. Require removal and explicit creation to replace a subscription.
- POST I/hooks/{id}/remove takes no other fields. Mark it removed, stop
  waiting work and return {ok:true}. Repeat removal succeeds. Omit
  removed subscriptions from the list. Preserve history and audit actual
  additions and removals. Removal prevents new attempts. A request already
  admitted for transmission may arrive.

## Delivering an event

In the transaction that creates a human issue or PR, records a verified
merge, publishes a release or terminalizes a run, append one immutable
delivery for each matching subscription. Include reconciliation paths.
Match nonremoved subscriptions by repository, stored visibility generation
equal to the current one and selected type. Never evaluate the computed
active flag in this transaction.
Use a unique database key on subscription, event type and subject identity.
For a merge use the merge attempt ID. Never enqueue on receipt replay,
held or declined work, synthetic test events or a delivery itself. Suppress
issue.opened and pull.opened for declared automation to prevent feedback.
No network calls or configuration reads inside the transaction. A worker
checks destination identity again before any send.

Record the repository visibility generation in the transaction admitting
each run or merge attempt. Only send completion events if that generation
still matches at completion, including after reconciliation. Treat earlier
rows without a captured generation as ineligible. Use separate admission
records or nullable columns that preserve all existing SQL triggers.
No backfill of events. Emit run.completed for success, failed, cancelled,
blocked and stale. It means the run ended, even when no command executed.
Never emit for a recovery_required state. The event carries no outcome.

Allow up to 1,000 waiting or sending rows per repository. Consider
subscriptions in ascending ID order. When there is no room, increment
the subscription's missed count and record last_missed_at in the same
transaction. Skip that delivery, leave the primary write intact and
never backfill it on replay. Show the count and last missed event time
to the owner in both clients, with a warning that the receiver may need
to reconcile its state. On visibility change stop all waiting rows for
the old generation. Running transmissions follow the admission rule below.

Use a stable delivery UUID per row. Store the exact compact UTF-8 JSON
body with sorted keys. Send only delivery, event, occurred_at, repo_id,
subject_id and oid. The issue or PR number identifies an opening.
For the other types use the merge attempt, release or run ID. Oid is
null for openings and the resulting merge commit, release source commit
or admitted run commit otherwise. No names, messages, file contents, logs,
account data or deep links. Use Content-Type application/json. Send
X-GP-Delivery (UUID), X-GP-Time (decimal Unix seconds) and X-GP-Signature
(sha256= followed by lowercase HMAC-SHA256 hex). Sign ASCII time, a dot,
ASCII UUID, a dot and the exact body in that order. Use the selected
destination's signing key. Receivers compare signatures in constant time,
check freshness within five minutes and durably deduplicate delivery
UUIDs before acting. A retry has the same ID and body with a fresh time
and signature.

Run manage.py deliver_events REPO_ID [--limit N] once, default 10,
maximum 50. Count only transmissions toward this limit. Finish within
60 seconds and never start a send with less than its full 10-second budget.
Stop expired or revoked rows without charging a transmission. After a
transport error or timeout skip that subscription for this invocation so
a slow recipient cannot consume the entire batch. Require GIT_PLATFORM_DELIVERY=1 on this process. The server
never sends. Hold a nonblocking per-repository delivery lock, separate
from Git writers. Take due rows in next_at then ID order. Before each
send reload configuration, recheck identity, active owner, subscription
and visibility version. Missing or invalid configuration pauses work.
On a configuration outage fail the worker command with a sanitized
diagnostic. Do not start or consume another attempt. An interrupted send
already consumed an attempt. Reconcile it even during an outage. A valid file with
a missing target or a changed binding stops the affected waiting delivery.
Owner deactivation, removal or visibility mismatch also stops it.
Commit the attempt number and sending state before network I/O. Keep
the SQL transaction short. Bound one attempt including connection, TLS,
headers and cleanup to 10 seconds. Do not follow redirects or retain
response bodies. Bound the header read to 32 KiB. Never expose exception
text, response content or arbitrary headers.

Use delivered for 2xx. Retry transport failure, timeout, 408, 429 or 5xx
after 30, 120 and 600 seconds, up to four attempts total. Stop with
failed on other HTTP responses or exhaustion. Use stopped for revoked
authority. A dropped response may mean the recipient acted. Mark that
attempt uncertain. An interrupted sending row found after acquiring the
exclusive lock also consumes its attempt and becomes uncertain. Keep
the same UUID and backoff. Never reset the attempt counter.

Committing sending admits one transmission. Revocation can race that
transmission. Preserve its actual outcome and uncertainty. Finalize only
the same sending row and attempt number. A 2xx stays delivered. On any
other outcome after confirmed revocation, including an interruption,
stop without retry. Never replace an attempt underneath the worker.
On takeover resolve abandoned sending attempts before admitting new
ones. After a response, use the remaining batch time to wait for SQLite
to record the result. If the database stays unavailable, recovery still
treats the unrecorded result as uncertain. A configuration outage cannot
erase an interruption. Record the uncertain attempt and leave any
eligible retry paused until configuration
is valid again.

Never start a transmission at or after 24 hours from occurred_at. Mark
an expired waiting row failed without consuming an attempt. Use occurred_at
to show the age of a delivery independently of the last transmission
time. If the next retry falls outside the window, mark failed immediately.
A waiting delivery alone has non-null next_at. An active attempt has
outcome sending, null finished_at, null http_status and uncertain=false.
At attempt count zero use last=null and attempts=[]. Otherwise last is
the highest-numbered attempt and attempts is in ascending order.
Use accepted for HTTP 2xx, rejected for every other complete final HTTP
response including 408, 429 and 5xx. Both have a numeric http_status and
uncertain=false. Transport errors, timeouts and interruptions always
carry null http_status and uncertain=true. An uncertain result means
there was no conclusive response. Even an HTTP error may follow a side
effect, so all retries need the same delivery ID.

- GET I/deliveries accepts optional before, hook and status filters.
  GET I/deliveries/{id} adds attempts to the summary. Use waiting,
  sending, delivered, failed and stopped. Include the last result and
  next_at as in the examples. An attempt has number, started_at,
  finished_at, outcome, http_status and uncertain. Outcome is sending,
  accepted, rejected, transport, timeout or interrupted. Unknown times
  and unavailable HTTP statuses are null. For interrupted attempts use
  recovery time as finished_at.
- POST I/deliveries/{id}/retry takes {attempt} with the last known
  attempt number. An owner can advance a waiting retry after a failure.
  Require confirmation of possible duplicate processing in the clients.
  Send no confirmation field beyond the attempt and UUID. This sets
  next_at to now and returns {ok:true}. It never performs a send.
  Reject an initial, superseded, sending, stopped or terminal attempt
  or one outside the 24-hour window with 409 delivery_unavailable.
  Check the state first. Removed or stale subscriptions also get
  409 delivery_unavailable. Absent, invalid or changed destination
  configuration on an otherwise eligible row gets 409 destination_changed.
  Refused retries leave the delivery unchanged. Audit actual changes.

## Declaring automated contributions

A sponsor can propose an issue or PR through a dedicated API. The
owner can decline, hold or allow those requests. The default is hold.
This is a declaration. An ordinary credential does not establish
whether a person used automation. Ordinary issue and PR writes keep
their existing contracts. Review advice has a separate policy.

- GET I/contribution-policy returns {version,mode,visibility,visibility_version} for members, starting
  at 0 and hold. POST takes {version,mode}. Owner only. Accept decline,
  hold or allow. Check the expected version before a no-op. Use 409
  policy_changed for stale writes. Audit and increment on actual changes,
  returning {ok:true}. A policy edit never publishes a held contribution.
- POST I/contributions takes {kind,tool,title,body,visibility,visibility_version,version}.
  Kind is issue or pull. Tool uses the workflow name grammar. For pull
  require four additional fields, base, head, base_oid and head_oid.
  Require can_collaborate for issues and can_push for pulls. Use the
  original creation validation and size limits. Require current policy
  version and audience. Pin the visibility version, sponsor identity
  and credential, payload, and both PR tips. Bind bearer submissions to
  the original token ID, digest, user, scope and repository. For browser
  submissions store the user ID and a digest of the Django session auth
  hash. Compare to the active user's current hash at publication. Logout
  or expiry alone leaves a proposal intact. Password changes, recovery
  or token revocation prevent approval. Explain this distinction before
  submission, including how the sponsor can withdraw a pending proposal.
  Apply the same Git writer lock, visibility recheck and freshness rules as review writes.
  Check current authority, receipt replay, input validity (400 invalid_input),
  audience (409 visibility_changed), version (409 policy_changed), mode
  (403 automation_declined), PR pins and limits, in that order. Validate
  the envelope and request ID before replay. For a new PR use 404
  ref_not_found on a missing branch, 409 revision_changed on a moved
  tip, 400 invalid_input for no common ancestor or an empty comparison,
  and 413 limit_exceeded for excess changes.
  Hold stores a pending
  submission only. Allow creates the actual issue or pull immediately.
  Return an immutable {id} receipt. After current authorization resolve
  exact replay before policy and freshness tests. Never turn an old
  acknowledgment into a new publication.
- GET I/contributions pages pending, accepted and rejected submissions.
  An unrestricted owner sees all. Other members see only their own
  within current submission permissions. A read-only scoped member
  sees an empty list and gets 404 not_found on detail. Support optional state and
  before. GET I/contributions/{id} adds body and pins. See examples.
  Limit pending submissions to 100 per repository and 10 per sponsor.
  Exceeding either returns 413 limit_exceeded. Avoid embedding bodies
  in lists or audit rows.
- POST I/contributions/{id}/decide takes {decision}, accept or reject.
  Require can_collaborate before lookup. Acceptance also requires
  can_administer before lookup. Return 403 forbidden if either required
  capability is missing. A non-owner rejection outside the caller's
  readable submission set gets 404 not_found. The owner or original sponsor
  may reject. A sponsor needs the corresponding current submission right
  to read, reject or replay. A downgraded writer who can still open issues
  loses access to their PR submissions. An unrestricted owner can reject
  independently of the sponsor. A final decision gets
  409 contribution_decided except on exact replay. Rejection stays available when the source disappears
  or the author loses access, at least to the owner. For acceptance
  revalidate original sponsor, credential, current grants, current policy
  (hold or allow), audience generation and both tips. Changed or missing
  inputs prevent publication. Use 409 contribution_stale and allow
  rejection. Apply existing issue and PR limits at publication. A new
  acceptance or rejection returns {ok:true} and records an audit row.

Publication, decision, receipt, authorship, activity and ordinary inbox
notifications commit together. The sponsor remains the author. Preserve
one-to-one repository-local attribution in SQL even if the owner
moderates it. Submission and decision receipts use their acting principals
and the shared Receipt namespace. Generate a separate internal UUID for
Pull.request_id. Never reuse either client UUID or expose that internal
ID. Ordinary PR creation can use the same client-supplied UUID independently.
Never allow a declared contribution to create an approval, check or
merge. GET R/issues/{number}/automation and GET R/pulls/{number}/automation
use the same visibility rules as the published subject. Return {tool}
with null for ordinary work. Only tool and the already public authorship
are visible to visitors. Keep private moderation data out of those reads.
Leave old list and detail shapes intact.

## Recovery

Migration 0010 follows workflow execution. Guard all identity, ownership,
uniqueness and terminal state invariants in SQL. Require delivery and
outcome enums, an immutable payload and subscription identity, zero to
four attempts, unique consecutive attempt numbers per delivery, and
next_at exactly for waiting rows. A completed attempt or terminal
delivery cannot be changed or replaced. Enforce the contribution state,
a subject number exactly on acceptance, a single repository-local
attribution per published issue or PR and immutable final decisions.
Preserve existing triggers. Refuse reversal while any integration
history exists. Stop delivery before backup or restore. An
older copy may contain work that a receiver already handled or a removed
subscription. Keep sending disabled after restore. Provide an offline
`manage.py disarm_deliveries` command with no arguments that covers all
repositories. Acquire each delivery lock without blocking, in repository
ID order, and fail with a nonzero exit on contention. Report counts,
preserve interrupted attempts as uncertain, retire subscriptions and
stop outstanding work without sending. Record operator removals with
null audit actor. A partial run is safe to repeat.
Require owner re-enrollment. A restored database cannot distinguish
itself from the original, so operators must disarm it before starting any
delivery timer. Review
held contributions and account revocations before reopening access.

## Using integrations

Settings → Integrations is owner-only at /repos/{id}/settings?tab=integrations.
Keep tab guards and refresh behavior from Automation. Group subscriptions,
delivery history and contribution policy separately. Show absent or invalid
configuration with an explanation. List only operator-approved destinations.
Before subscribing show the exact hostname, selected events, visibility,
payload fields and what stays private. Confirm removal. Show event type,
target, time, outcome, attempt count and uncertainty. Link to a selected
delivery with delivery={id}. Filters use hook, status and before. Preserve
context when returning from detail. On phones switch to the detail and
focus its heading. Back removes only delivery. Wrap IDs at 320px and
use page scrolling. Offer an early retry only when eligible.

Link members to /repos/{id}/contributions and /repos/{id}/contributions/{id} from
the existing Issues and Pull requests pages. Identify the sponsor and tool.
Separate moderation from public discussion. Keep held bodies and pins
private. Include a state filter and before cursor. Provide explicit
confirmation for publishing and rejecting. Show the eventual issue or PR
link after acceptance. Add an optional declaration to the existing new
issue and PR forms. Preview policy, public label, audience and frozen tips
before submission. Use the exact branch lookup for each tip. No user
interaction sends anything to a provider. Mark published automated
issue and PR detail pages with the tool name beside the author.
A missing attribution route means authorship is unknown. Never infer
human authorship from absence. Support keyboard and 320px layouts.
Allow both contribution routes in the existing sign-in return validator.
A missing integration route (404 not_found) must leave
ordinary creation, Settings and CLI actions usable. A 403 automation_declined
means policy refusal. Retain the draft and renew policy without triggering
the shared automation access-denial handler.

Use the same current-authority, dirty-state, uncertain-request and token
masking rules as [Runs](runs.md). Clear private views immediately after
confirmed denial. Preserve the original submission across transient
errors. Recheck before a new attempt on a changed policy or revision.
Use an explicit new UUID if the inputs change.

CLI R, H, D and C are positive repository, subscription, delivery and
contribution IDs. Follow existing --json, --request-id and usage rules.
Offer --before on paged lists and --anonymous only on attribution. Describe
the mandatory origin, visibility and events flags in subscribe help.
Echo the confirmed hostname, visibility and event set on stderr before
subscribing, preserving JSON stdout. Omitted body defaults to an empty
string sent explicitly.
Every write prints the request UUID on stderr before submission. Retry
uses the same payload. Read the decision or submission again for current
state. A successful receipt may describe an earlier acknowledgment.

```text
hook list R
hook extensions R
hook subscribe R NAME --generation G --origin ORIGIN --revision HASH --events CSV --visibility VISIBILITY --visibility-version VISIBLE_VERSION
hook remove R H
hook deliveries R [--hook H] [--status STATUS]
hook show R D
hook retry R D --attempt N --confirm-duplicate
contribution policy R
contribution set-policy R MODE --version V
contribution list R [--state STATE]
contribution show R C
contribution submit R issue --tool TOOL --title TITLE [--body BODY] --visibility VISIBILITY --visibility-version VISIBLE_VERSION --version V
contribution submit R pull --tool TOOL --title TITLE [--body BODY] --visibility VISIBILITY --visibility-version VISIBLE_VERSION --version V --base BASE --head HEAD --base-oid OID --head-oid OID
contribution decide R C accept|reject
contribution attribution R issue|pull NUMBER
```

### Signature test vector

Use the byte sequence 0 through 31 as a public test input, never as a
configured credential. The fixture contains the exact body, timestamp
and signature. Hash the body string as UTF-8 without a trailing newline.
The timestamp belongs to the transmission, while occurred_at records the
event. Tests fix the clock when checking freshness.
