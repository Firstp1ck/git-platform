# Operator-managed extensions

A repository owner can already subscribe to a signed event destination.
An operator cannot describe what a service does or restrict which event
types it can receive. Let the operator publish a release notifier that
can only receive release.published. Let the owner inspect its permissions,
enable it, see delivery history and remove it without contacting the service.

Astra implements this plan on the themes and extensions task branch.
Sol reviews the integrated result. Preserve the [delivery contract](../../wiki/integrations.md)
and [private-space isolation](../../wiki/private-spaces.md).

## Extension interface

1. Extend an existing operator destination with an optional extension
   manifest. Its destination name is its stable ID. Require manifestVersion
   1, a bounded plain-text title, description, version and a nonempty,
   duplicate-free list of allowed events from the five existing types.
   Allow one optional help link as a simple absolute path on the approved
   HTTPS origin. Reject unknown fields and unsupported versions. Keep
   signing material, receiver address and delivery path private. Provide
   a local management command to validate configuration and list safe
   metadata without sending anything. Supply a release notifier example.
2. Include the entire manifest in the existing destination revision.
   Keep revisions byte-compatible for plain destinations. A manifest
   change, permission change or rotation invalidates old approval. Check
   the event subset in the backend on every new subscription, including
   direct legacy requests. Recheck binding and permissions before retries
   and worker admission. Reuse the existing transaction, UUID receipts,
   approval of origin and visibility generation, audit, queue and limits.
   No independent installation table or second sender. Keep plain
   subscriptions working. Document that an invalid destinations file
   pauses sends across the file, and validate a candidate before replacing it.
3. Add owner-only GET /api/v1/repos/{id}/integrations/extensions for
   sanitized manifests keyed by name and revision. Preserve the exact
   hooks response because gp validates every key. Use existing hook
   writes for install and removal. A legacy client still confirms the
   selected events and destination. Reject disallowed selections with a
   useful error. Advertise the new operation in the API catalog as needed.
   Provide CLI discovery of permitted events, version and purpose.
4. In Settings → Integrations show the service and permitted events at
   selection time. Match metadata to the exact revision. Keep one form
   and one installed list, with a platform-rendered detail area, optional
   help link, visible recipient, audience, selected events and actual
   payload fields. Preserve the independent contribution and advice
   controls. No embedded content, remote scripts, fetched icons or
   network access on page load. Use the application's typography,
   surfaces and action colors. Stack at 320px. Keep keyboard access,
   cancellation, pending state, failure recovery and removal focus.
   Handle legacy 404, empty, unavailable and changed catalogs distinctly.
   Clear stale approvals. Never label an old installation with a new
   manifest. Keep delivery inspection and removal usable during outages.
5. Document installation, upgrade order, disabling, removal, backups,
   safe rollback and a receiver's delivery contract. Upgrade web and
   workers before adding manifests. Remove or retire affected subscriptions
   before downgrading. Treat permission expansion as a new owner decision.
   Removal stops waiting work. A transmission already admitted may arrive.
   Restore offline with the existing disarm procedure.

## What a service can do

A service runs separately and receives only approved events. Preserve
the signed minimal payload, retry schedule, deduplication ID and pinned
public HTTPS transport. The worker alone transmits. A run completion
does not reveal success. Never include private-space activity, source,
messages or credentials. No repository token is issued by installation.

The first UI contribution is the service detail and help link rendered
by Git Platform. Add richer cards only for a concrete data source with
defined read permissions. A future external check needs a separate
producer identity, exact PR generation and both tips, stale-result
rejection and an explicit merge-policy decision. It cannot impersonate
a runner or a manual attestation. Defer arbitrary plugins, new event
families, private-network transports and MCP to separate work.

## Acceptance and delivery

- Exercise a release-only manifest through the operator command, owner
  web and CLI. A second owner cannot see or install it on this repository.
  A forged issue selection fails. A release queues exactly one immutable
  delivery. Verify its signed payload and deduplication with the existing
  disposable receiver. No real endpoint or live configuration is used.
- Change the manifest between preview and submission, then between enqueue
  and transmission. Verify stale approval fails, no old work reaches the
  replacement, a lost response replays safely and removal remains available.
  Check deactivated owners, visibility changes, Hybrid private activity,
  ordinary hooks, older clients, invalid files and offline restoration.
- Run focused checks and scripts/check.sh through the launcher. Inspect
  desktop and phone captures and test failure recovery. Sol reviews this
  worker's contract after integration. Record fixes and gaps before archive.

## Binding the two reads

The owner catalog returns configuration, destinations and subscriptions.
Return every configured destination with name, revision and manifest
(null for a plain destination). Return each nonremoved subscription's ID
and stored revision. Match installed metadata by subscription ID, name
and exact revision. Omit the description when the binding is unavailable.
The legacy hooks list has no installed revision and must keep its shape.

Refresh both reads together on retry, rejection or a successful change.
Only a legacy 404 not_found allows the old form without a catalog.
Otherwise gate new subscriptions on matching configuration and destination
revisions. Keep inspection and removal independent of catalog failures.
Clear confirmation and prune disallowed events when the target or catalog
changes. Preserve the exact pending request for uncertain receipt replay.
After authorization and replay, check a valid request's audience and
destination revision before the event subset. Return 409 destination_changed
on stale configuration and 400 invalid_input on a fresh disallowed event.
Open help in a separate tab with the visible HTTPS address and noopener
noreferrer. After removal focus the next row action or the subscriptions
heading. Test both response orders, rotation with unchanged generation,
stale consent, removal during an outage and permission loss.

## Problems

The first design council used Sol for the implementation perspective.
Opus exhausted its Claude Code and Antigravity quotas. Astra and Sol
agreed with the initial design. Neon identified the edge cases specified
above. The council had two distinct inference providers.

The isolated extension checkout lacked the shared catalog test change.
The integrated access checks now cover the owner-only catalog. The Sol
review found two issues. An exact file rollback can reactivate matching
approvals, so the operator guide requires a fresh generation and a test
checks that pending deliveries stop. Keyboard focus was lost after a
successful removal followed by a failed read. Chromium reproduced the
failure and verified recovery after the permission check. The focused
run passed 38 backend, 15 CLI and 22 browser tests.

The initial browser restore drill failed when the shared fixture gave
an older server a manifest. Only the current acceptance scenario now
enables the release notifier. The legacy server gets the original plain
destination. The complete restore drill then passed, including delivery
disarm, replay and the previous clients.
