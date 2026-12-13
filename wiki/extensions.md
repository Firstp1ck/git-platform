# Operator-managed extensions

A repository owner can subscribe to a release notifier without giving it
a repository token. The operator configures the receiver and limits it to
`release.published`. Git Platform shows its purpose and permissions in
**Settings → Integrations**. Only the delivery worker sends events.

## Publish a release notifier

1. Upgrade the web server and every delivery worker before adding a
   manifest. An older process rejects the entire file when it sees an
   unfamiliar field. Leave existing plain destinations unchanged.
2. Configure the service separately. Give it a unique random signing key
   and a public HTTPS endpoint. Follow the [destination file rules](integrations.md#selecting-a-destination)
   for the pinned IP address, hostname, delivery path and key. Keep the
   file outside the data and web directories, owned by the service account
   with mode `0600`.
3. Prepare a candidate copy of the complete file. Add a destination named
   `releases` to its `destinations` array. Include all seven ordinary
   destination fields and set its `manifest` field to the
   [release notifier example](fixtures/extensions.json).
4. Run the following from the checkout root as the service account, using
   the installation's `GIT_PLATFORM_DATA` and an absolute candidate path.

   ```sh
   backend/.venv/bin/python backend/manage.py check_extensions /etc/git-platform/destinations.next
   ```

   The command lists each name, generation, origin, revision and public
   manifest. It sends nothing. A nonzero exit means the file needs attention.
   **One invalid record pauses new subscriptions and sends for every
   destination in the file.** Keep the current file in place until the
   candidate passes.
5. Replace the file atomically on the same filesystem. Make sure web and
   worker processes see the same file at `GIT_PLATFORM_DESTINATIONS`.
   Run the command without a path to check that file. Keep
   `GIT_PLATFORM_DELIVERY=1` confined to the [delivery worker](integrations.md#delivering-an-event).

The destination name is the stable service ID. Omitting `manifest` leaves a
plain destination eligible for all five event types. A manifest requires
integer `manifestVersion` 1 and nonblank single-line printable text for
`title`, `description` and `version`, up to 80, 500 and 32 characters
respectively. Keep secrets, delivery paths and pinned addresses out of
these public fields. Git Platform renders them as text.

Set `allowedEvents` to a nonempty array of distinct names chosen from
`issue.opened`, `pull.opened`, `pull.merged`, `release.published` and
`run.completed`. The only optional field is `helpPath`. Use a simple
absolute path on the approved origin, with the same syntax as the delivery
path and a different value. The help link opens in another tab only when
the owner follows it. Unknown fields and unsupported versions invalidate
the file.

## Subscribe and inspect delivery

As an unrestricted owner, open **Settings → Integrations**. Choose
`releases`, check the recipient, purpose and version, then select
`release.published`. Review the repository visibility and payload,
confirm sharing and choose **Subscribe**. Use **Delivery history** to
inspect attempts, including uncertain results. Signing out leaves the
subscription active. **Remove** stops waiting work and preserves history.
A transmission the worker already admitted may still arrive.

With the [CLI](../cli/README.md#send-repository-events-to-an-approved-service),
compare `gp hook extensions R` with `gp hook list R` for repository ID
`R`. Match the destination name and full revision before subscribing.
Use the same UUID and fields to retry a lost response. A receipt confirms
the original write. Read the list again for current state.

The owner-only `GET /api/v1/repos/{id}/integrations/extensions` returns
`configuration`, `destinations` and `subscriptions`. Each destination has
`name`, `revision` and `manifest`, which is null for a plain destination.
Each nonremoved subscription has `id`, `name` and its stored `revision`.
Match the configuration and every destination revision against the
[hooks response](integrations.md#selecting-a-destination). Show installed
details only when the subscription ID, name and approved revision agree.
Refresh both reads on changes or failures. Only a legacy `404 not_found`
allows subscription without this catalog. Catalog outages leave history
and removal available.

## Receive an event

Verify the [signed delivery](integrations.md#delivering-an-event) over the
exact request bytes. Check the timestamp within five minutes, compare
the HMAC in constant time and match the header UUID to `delivery`. Record
the UUID durably with the notification before acknowledging it. After a
lost reply, acknowledge a duplicate without notifying the team again.
Retries use the original body and UUID with a fresh timestamp and
signature. Eligible failures retry after 30, 120 and 600 seconds within
24 hours of the event.

For a release, `subject_id` identifies the release and `oid` identifies its
source commit. The other fields are `delivery`, `event`, `occurred_at` and
`repo_id`. The receiver gets no source files, messages, credentials or
private space activity. A run completion reveals no outcome. Subscribing
grants no right to submit contributions, report checks or approve merges.

## Change, disable or restore a service

Any change to the destination or manifest changes the revision, even a
description edit. Use a fresh, increasing generation when replacing a
recipient or key, changing permissions, rolling back a manifest or
re-enabling a service. The owner must remove the inactive subscription
and review a new one. Waiting events cannot transfer to the replacement.

For example, if generation 8 narrows the events from generation 7, use
generation 9 to bring back the older event list. **Copying the exact
generation 7 record back can reactivate its unremoved approvals and
waiting deliveries.** The revision identifies the configuration content.
The server has no record of intermediate file edits.

To disable one service, remove its entire destination from a validated
file. Removing just the manifest makes a plain destination available for
new subscriptions. To pause all sends, stop delivery workers. Before
downgrading, stop workers, retire affected subscriptions and restore a
compatible file without manifests. If owners cannot retire them
individually, the offline disarm command retires **all** subscriptions.

Stop delivery before backup. Protect the private destination file and
keys separately from application data. Restore offline with delivery
disabled. Run `backend/.venv/bin/python backend/manage.py disarm_deliveries`
against the restored data before starting any delivery timer. Resolve
lock contention and repeat until it succeeds. Follow the
[recovery procedure](integrations.md#recovery), validate the configuration
and require owners to subscribe again.
