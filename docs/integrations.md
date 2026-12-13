# Repository events and declared contributions

A repository owner can send a small set of events to an approved service
and screen automated issues and pull requests before publication. A
contributor can see what happened to a submission without creating a
second one. The [automation design](automation.md) keeps delivery,
[workflow execution](runs.md) and user-initiated review advice separate.

This proposal covers the first two integration workflows. Use the
[examples](fixtures/integrations.json) for the web, CLI and API. R means
/api/v1/repos/{id} and I means R/integrations. Follow the existing
[account permissions](identity.md) and [receipt rules](collaboration.md).
All POSTs require a UUID request_id and string fields. Unknown or repeated
fields get 400 invalid_input. Successful writes return 200. Lists with a
cursor use optional exclusive before, newest integer ID first, 50 items
and {items,next}. Return null on the last page. Times are UTC.

Check permissions before private lookups, before replay and again inside
the final write transaction. Use repository_not_found for hidden repos,
auth_required for anonymous public visitors on private actions and
forbidden for insufficient privileges. Use not_found for unknown or
inaccessible child records. Only an unrestricted owner can read or edit
delivery settings, inspect delivery history or moderate other people's
submissions. Store one immutable receipt per author and request ID.
A mismatch gets 409 request_id_conflict. For an authorized replay,
return the original response before checking mutable configuration. Keep ordinary user, package and workflow credentials distinct.

## Selecting a destination

Only the operator can configure targets. With GIT_PLATFORM_DESTINATIONS
unset, expose no destinations and perform no sends. Otherwise read an
absolute path to a regular private file owned by the service account
with mode 0600. Reject symlinks. Limit the file to 64 KiB and 32 unique
targets. The file is outside repositories, static assets and backups.
Operators provision signing material separately from the application.

The JSON file has a destinations array. Each record has name, generation,
host, port, address, path and key. Name uses the workflow name grammar.
Generation is an operator-assigned positive integer. Host is a lowercase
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
file prevents new subscriptions and sends. Return 503 service_unavailable
for new subscriptions if configuration is invalid. Keep inspection and removal of
existing subscriptions usable. Bind saved subscriptions to the complete
target using HMAC-SHA256 with an installation-private key and a distinct
destination domain prefix. Return that opaque 64-character lowercase
hex binding as revision. Require the exact revision at creation. Any change,
including rotation, requires new owner confirmation. Never redirect a
queued delivery to a replacement target. Operators change generation
whenever they replace the recipient or key.

- GET I/hooks returns {destinations,items,configuration}. Configuration
  is ready, absent or invalid. Destinations lists {name,generation,origin,revision}
  in name order. Origin shows the HTTPS hostname. Items lists subscriptions
  by ascending ID with {id,name,generation,origin,events,visibility,active}.
  Keep the approved origin even after removal. Active requires a matching
  configured destination, current visibility generation and no removal.
- POST I/hooks takes {name,generation,origin,revision,events,visibility}. Confirm
  the exact destination name, generation, origin, audience and data
  category. Events is a comma-separated set drawn from issue.opened,
  pull.opened, pull.merged, release.published and run.completed. Require
  at least one, no duplicates, and return sorted arrays. A changed target
  gets 409 destination_changed. A changed audience gets 409 visibility_changed.
  Return {id}. Permit at most one nonremoved subscription per name in a
  repository, with 409 subscription_exists for a duplicate. Keep old IDs
  reserved. Require removal and explicit creation to replace a subscription.
- POST I/hooks/{id}/remove takes no other fields. Mark it removed, stop
  outstanding work and return {ok:true}. Repeat removal succeeds. Omit
  removed subscriptions from the list. Preserve history and audit actual
  additions and removals. Removal prevents new attempts. A request already
  admitted for transmission may arrive.

## Delivering an event

In the transaction that creates a human issue or PR, records a verified
merge, publishes a release or terminalizes a run, append one immutable
delivery for each matching subscription. Include reconciliation paths.
Match on repository, active visibility generation and selected type.
Use a unique database key on subscription, event type and subject identity.
For a merge use the merge attempt ID. Never enqueue on receipt replay,
held or declined work, synthetic test events or a delivery itself. Suppress
issue.opened and pull.opened for declared automation to prevent feedback.
No network calls or configuration reads inside the transaction. A worker
checks destination identity again before any send.

Use a stable delivery UUID per row. Store the exact compact UTF-8 JSON
body with sorted keys. Send only delivery, event, occurred_at, repo_id,
subject_id and oid. The issue or PR number identifies an opening.
For the other types use the merge attempt, release or run ID. Oid is
null for openings and the resulting merge commit, release source commit
or tested commit otherwise. No names, messages, file contents, logs,
account data or deep links. Use Content-Type application/json. Send
X-GP-Delivery (UUID), X-GP-Time (decimal Unix seconds) and X-GP-Signature
(sha256= followed by lowercase HMAC-SHA256 hex). Sign ASCII time, a dot,
ASCII UUID, a dot and the exact body in that order. Use the selected
destination's signing key. Receivers compare signatures in constant time,
check freshness within five minutes and durably deduplicate delivery
UUIDs before acting. A retry has the same ID and body with a fresh time
and signature.

Run manage.py deliver_events REPO_ID [--limit N] once, default 10,
maximum 50. Require GIT_PLATFORM_DELIVERY=1 on this process. The server
never sends. Hold a nonblocking per-repository delivery lock, separate
from Git writers. Take due rows in next_at then ID order. Before each
send reload configuration, recheck identity, active owner, subscription
and visibility version. Stop permanently on revocation or mismatch.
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

- GET I/deliveries accepts optional before, hook and status filters.
  GET I/deliveries/{id} adds attempts to the summary. Use waiting,
  sending, delivered, failed and stopped. Include the last result and
  next_at as in the examples. An attempt has number, started_at,
  finished_at, outcome, http_status and uncertain. Outcome is sending,
  accepted, rejected, transport, timeout or interrupted. Unknown times
  and unavailable HTTP statuses are null.
- POST I/deliveries/{id}/retry takes {attempt} with the last known
  attempt number. An owner can advance a waiting retry after a failure.
  Require confirmation of possible duplicate processing. This sets
  next_at to now and returns {ok:true}. It never performs a send.
  Reject an initial, superseded, sending, stopped or terminal attempt
  with 409 delivery_unavailable. Recheck authorization and the target
  before scheduling. Audit changes.

## Declaring automated contributions

A sponsor can propose an issue or PR through a dedicated API. The
owner can decline, hold or allow those requests. The default is hold.
This is a declaration. An ordinary credential does not establish
whether a person used automation. Ordinary issue and PR writes keep
their existing contracts. Review advice has a separate policy.

- GET I/contribution-policy returns {version,mode} for members, starting
  at 0 and hold. POST takes {version,mode}. Owner only. Accept decline,
  hold or allow. Check the expected version before a no-op. Use 409
  policy_changed for stale writes. Audit and increment on actual changes,
  returning {ok:true}. A policy edit never publishes a held contribution.
- POST I/contributions takes {kind,tool,title,body,visibility,version}.
  Kind is issue or pull. Tool uses the workflow name grammar. For pull
  require four additional fields, base, head, base_oid and head_oid.
  Require can_collaborate for issues and can_push for pulls. Use the
  original creation validation and size limits. Require current policy
  version and audience. Pin the visibility version, sponsor identity
  and credential, payload, and both PR tips. Apply the same Git writer
  lock, visibility recheck and freshness rules as review writes.
  Reject decline with 403 automation_declined. Hold stores a pending
  submission only. Allow creates the actual issue or pull immediately.
  Return an immutable {id} receipt. After current authorization resolve
  exact replay before policy and freshness tests. Never turn an old
  acknowledgment into a new publication.
- GET I/contributions pages pending, accepted and rejected submissions.
  An unrestricted owner sees all. Other members see only their own
  within current submission permissions. Support optional state and
  before. GET I/contributions/{id} adds body and pins. See examples.
  Limit pending submissions to 100 per repository and 10 per sponsor.
  Exceeding either returns 413 limit_exceeded. Avoid embedding bodies
  in lists or audit rows.
- POST I/contributions/{id}/decide takes {decision}, accept or reject.
  Only an unrestricted owner may accept. The owner or original sponsor
  may reject. A final decision gets 409 contribution_decided except on
  exact replay. Rejection stays available when the source disappears
  or the author loses access, at least to the owner. For acceptance
  revalidate original sponsor, credential, current grants, current policy
  (hold or allow), audience generation and both tips. Changed or missing
  inputs prevent publication. Use 409 contribution_stale and allow
  rejection. Apply existing issue and PR limits at publication. A new
  acceptance or rejection returns {ok:true} and records an audit row.

Publication, decision, receipt, authorship, activity and ordinary inbox
notifications commit together. The sponsor remains the author. Preserve
one-to-one repository-local attribution even if the owner moderates it.
Never allow a declared contribution to create an approval, check or
merge. GET R/issues/{number}/automation and GET R/pulls/{number}/automation
use the same visibility rules as the published subject. Return {tool}
with null for ordinary work. Only tool and the already public authorship
are visible to visitors. Keep private moderation data out of those reads.
Leave old list and detail shapes intact.

## Recovery

Migration 0010 follows workflow execution. Guard all identity, ownership,
uniqueness and terminal state invariants in SQL. Refuse reversal while any
integration history exists. Stop delivery before backup or restore. An
older copy may contain work that a receiver already handled or a removed
subscription. Keep sending disabled after restore. Provide an offline
manage.py disarm_deliveries command that retires subscriptions and stops
outstanding work without sending. Require owner re-enrollment. Review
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
context when returning from detail. Offer an early retry only when eligible.

Link members to /repos/{id}/contributions and /contributions/{id} from
the existing Issues and Pull requests pages. Identify the sponsor and tool.
Separate moderation from public discussion. Keep held bodies and pins
private. Include a state filter and before cursor. Provide explicit
confirmation for publishing and rejecting. Show the eventual issue or PR
link after acceptance. Add an optional declaration to the existing new
issue and PR forms. Preview policy, public label, audience and frozen tips
before submission. Use the exact branch lookup for each tip. No user
interaction sends anything to a provider. Mark published automated
issue and PR detail pages with the tool name beside the author.
On older hosts a missing attribution route means unknown. Never infer
human authorship from absence. Support keyboard and 320px layouts.

Use the same current-authority, dirty-state, uncertain-request and token
masking rules as [Runs](runs.md). Clear private views immediately after
confirmed denial. Preserve the original submission across transient
errors. Recheck before a new attempt on a changed policy or revision.
Use an explicit new UUID if the inputs change.

CLI R, H, D and C are positive repository, subscription, delivery and
contribution IDs. Follow existing --json, --request-id and usage rules.
Offer --before on paged lists and --anonymous only on attribution. Show
the selected hostname, visibility and event list in the subscribe help.
Every write prints the request UUID on stderr before submission. Retry
uses the same payload. Read the decision or submission again for current
state. A successful receipt may describe an earlier acknowledgment.

```text
hook list R
hook subscribe R NAME --generation G --origin ORIGIN --revision HASH --events CSV --visibility VISIBILITY
hook remove R H
hook deliveries R [--hook H] [--status STATUS]
hook show R D
hook retry R D --attempt N --confirm-duplicate
contribution policy R
contribution set-policy R MODE --version V
contribution list R [--state STATE]
contribution show R C
contribution submit R issue --tool TOOL --title TITLE --body BODY --visibility VISIBILITY --version V
contribution submit R pull --tool TOOL --title TITLE --body BODY --visibility VISIBILITY --version V --base BASE --head HEAD --base-oid OID --head-oid OID
contribution decide R C accept|reject
contribution attribution R issue|pull NUMBER
```

### Signature test vector

Use the byte sequence 0 through 31 as a public test input, never as a
configured credential. The fixture contains the exact body, timestamp
and signature. Hash the body string as UTF-8 without a trailing newline.
The timestamp belongs to the transmission, while occurred_at records the
event. Tests fix the clock when checking freshness.
