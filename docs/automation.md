# Running and reviewing repository automation

A maintainer wants tests to run on the exact change under review. The
test must finish in isolation and the result must belong to the current
revision. A reviewer can ask an agent for advice separately. The person
decides what to send, what to share and how to vote.

This design extends [review and merge](landing.md) and
[distribution](distribution.md). It covers scheduled work, reusable
definitions and external dispatch from [the research](research-gaps.md)
and the [review agent request](github-research/firstpick-feedback.md#f5-choosing-a-review-agent).
All new features start disabled. The operator enables execution and
outbound delivery independently. Starting the website runs neither.

## Ownership and delivery order

1. **Workflows and runs** use the existing repository, revision, account
   and receipt boundaries. Django and SQLite own immutable definitions,
   observations, scheduled slots, attempts and results. A separate Linux
   process claims work. Git supplies source at the pinned commit. A
   protected branch may require a runner result in addition to manual
   checks. An external dispatcher can request work with a limited token.
2. **Integrations and review agents** consume events and reviewed tips.
   Operator-approved destinations receive signed deliveries. Repository
   owners control declared automation and agent reviews. A local client
   handles the user's own provider connection. The service stores only
   advice a person explicitly shares.

Keep the existing process model until measured contention or several
hosts require a broker. Use distinct management commands for scheduling,
running and delivering. Run one iteration per invocation, with a bounded
batch size and operator-managed timers. No process waits on a provider,
a subprocess or Git inside a SQLite transaction.

### Access

| Person or credential | Allowed operations |
| --- | --- |
| Guest or signed-in visitor | See the existing public review with a generic outstanding checks message. |
| Member, including a scoped read token | Inspect runs, versions, logs and shared advice for that repository. |
| Writer | Also submit or cancel an eligible run for a published workflow. |
| Unrestricted owner | Also manage definitions, triggers, required checks, agent policy and subscriptions. |
| Dispatch token | Submit one allowed workflow on its configured branch, without browsing or reporting a result. |
| Job | Read the exported source and write temporary output. No host identity. |

Use existing private repository denials. On a public repository a guest
requesting private automation data gets 401 auth_required and a signed-in
visitor gets 403 forbidden. Check effective rights before resolving any
workflow, attempt, log or previous receipt. Require current membership
for sensitive reads. Recheck principal, grants and visibility version
after mixed Git and SQL reads. Keep credentials and any private names
out of public summaries, feeds, notifications and diagnostics.

## Workflows and runs

The owner publishes a versioned definition. Never load the instructions
to execute from a candidate branch. A definition can use a test script
from the checkout, so treat all commands as untrusted. Pin each reused
definition by ID in the same repository. Validate and show the fully
expanded steps and triggers before publishing. Reject cycles, excess
work, unknown fields and unbounded arguments. Editing creates a new
version. Preserve the old definition with historical attempts. A change
to a reusable definition leaves existing callers pinned to their
reviewed dependency.

A run records why it was admitted, its version, branch and commit,
and, on a pull request, the number, generation and both tip IDs.
A retry of the same submission returns the same ID. A deliberate rerun
creates a new ID linked to the original. Check authority again when
claiming and before accepting output. Revoke obsolete approvals to run
without losing evidence of past results. A changed source requires a
fresh confirmation.

- Manual and API dispatch require a precise commit. Bind manual work to
  the original credential as for the merge queue. Account recovery and
  explicit revocation must stop queued use of a credential.
- A dedicated dispatch token belongs to one repository, workflow and
  issuer. Use password confirmation, an issuance ID, single disclosure,
  a separate token list and family-specific revocation as for packages.
  It cannot read logs, use Git, select a different branch or pass a
  required PR check.
- For scheduled work use UTC slots, one admission per workflow version
  and slot. Coalesce missed periods into the most recent due slot.
  Running the scheduler twice must not produce duplicate work.
- For watched branch and PR changes compare actual commit IDs under the
  repository writer lock. Track PR open, reopen and changed tips. Record
  observation and job admission together. Branch deletion cannot create
  a run with an invented commit. The scheduler tests the latest observed
  revision. Intermediate commits between scans may never run. Label
  this trigger as a branch change observed at scan time. Record missing
  refs too, so a later recreation can start work.

### Execution and recovery

Use the existing supervised Git adapter to export regular files at the
captured commit to an empty private directory. Check path components,
modes, sizes, file count and total bytes before use. Reject symlinks,
submodules, traversal, ambiguous names and special files. Do not expose
the bare repository, Git configuration, host home, sockets or application
data. Keep the repository lock out of execution.

Use a fresh bubblewrap sandbox on Linux with separate namespaces,
dropped capabilities, explicit user namespace isolation and further
user namespaces disabled. Mount only the controlled runtime and source
read-only. Provide private, size-limited scratch, a minimal environment,
no stdin and no external network. Run a fixed argument vector. Never
evaluate a command string in the host shell. A source file or job output
cannot select a host path, set environment variables on the host or
issue a platform command.

Before executing any job, verify its own systemd scope, inherited parent
slice and actual CPU, memory, swap, task and runtime limits. Refuse to
run when enforcement is unavailable. Contain descendants in the same
scope. Bound stdout and stderr and drain both. Stop the entire scope on
timeout, cancellation or overflow. Check it is empty and remove scratch
before reporting a terminal result. Treat this as a shared-kernel
installation. Assess isolation separately before admitting hostile
tenants to a production machine.

Use a unique claim and durable scope identity for each attempt. Check
the claim on each write. A second process cannot claim the same run or
publish a stale worker's result. Recover an interrupted job by inspecting
and stopping its verified scope, recording the outcome and releasing
only its own temporary directory. An uncertain identity requires operator
attention. Never restart a command implicitly. A restored installation
must reconcile pending work before enabling execution or delivery.

### What counts at merge time

Keep the manual check history and legacy review response shapes. Provide
a separate member-only endpoint for runner results. Use the existing
checks_required blocker once if either kind is incomplete. Do not reveal
private workflow names, count, logs or triggers through guest responses.
Update old manual-only wording in the web and CLI.

Keep runner requirements separate from manual names. The owner selects
a PR workflow for a protected branch. The latest qualifying admission
for its current version, PR number, generation and both commit IDs
determines the result. A new pending run immediately supersedes an older
success. A later completion of an older job cannot reinstate that success.
A missing, disabled, cancelled, failed or stale check blocks publication.
Branch-only runs, external dispatch, manual reports and agent advice
never satisfy a runner requirement.

Apply the same decision in the review summary, merge admission, queue
dispatch and final publication transaction. An old policy editor cannot
silently delete a runner requirement by changing a manual check or
removing protection. Use the existing optimistic version checks.

### Reading and operating a run

Give members a Runs link at /repos/{id}/runs. Filter by status, workflow,
trigger and ref with state in the URL. Keep the filters when returning
from /runs/{id}. Lead with the outcome or the current step and the
available recovery. Show the trigger, actor, version, source IDs, step
duration, previous attempt and permission-appropriate actions. Refresh
explicitly. A submission receipt confirms admission only. Show cancellation
as pending until the worker stops.

Keep logs private and ordered. Render numbered inert text, visibly
escape control characters and mark truncated or expired output. Search
literally within retained output, with step selection, context and links
to line numbers. Keep log queries out of page URLs. Preserve reading
position on refresh and distinguish unavailable output from no matches.
Use Settings → Automation for owners and Account for dispatch credentials.
Keep keyboard focus and all recovery controls usable at 320px.

## Integrations and review agents

### Signed events

An operator configures named HTTPS destinations and signing keys outside
the repository. The owner can choose an allowed destination and event
types for their repository. Show exactly which fields leave the server
before confirmation. Repository data cannot supply a URL, proxy,
authorization header or signing key. Disable redirects. Enforce the
operator’s destination restrictions at connection time. Connect directly
to the pinned IP without DNS and verify TLS for the configured hostname. Permit a local receiver only in the isolated acceptance setup.

Store an event and its immutable delivery instructions transactionally.
Include only IDs, event type, timestamp and the required revision
identifiers. Keep issue bodies, private logs and user credentials out
of payloads. Record an attempt before sending. Sign the timestamp,
delivery UUID and exact body with HMAC-SHA256. A receiver can authenticate
the bytes, check freshness and deduplicate the UUID. A lost response
does not prove that the receiver failed to act.

Recheck the subscription, destination identity, visibility version and
authorization before every attempt. Stop on revocation. Retry transient
transport errors, HTTP 408, 429 and 5xx with bounded backoff and the same
delivery ID, at most four attempts in total. Show sanitized outcomes,
next retry time and delivery history to the owner. Warn before manually
retrying an uncertain outcome. Never display the response body or key.

### Declared automation

Owners can decline, hold for human review or allow declared automated
contributions. Attribute an accepted contribution to its human sponsor
and label the automation. Hold notifications and follow-up events until
approval. Prevent automatic feedback loops. Apply policy on the actual
write and on retries. Explain that credentials alone cannot identify
undisclosed automation. Keep review-agent permission a separate setting.

### Requesting advice

The web review tab offers a local command for the selected revision.
The user chooses Google, OpenAI or Anthropic and either direct API use
or their own signed-in provider tool. The web server never receives an
API key, a subscription login or a harness session. A deployment can
disable agent reviews or limit available choices. Keep external calls
off until a user explicitly confirms one specific request.

1. Preview the exact review instructions and diff on the user's machine.
   Include provider, access method, model, destination, charge warning,
   files omitted, PR generation, both commits and a digest binding the
   complete request. Treat repository content as untrusted input.
2. Require confirmation of that digest. Check membership, policy and
   both tips again. If any input changed, require a new preview. Run
   once under a bounded deadline. No automatic retries, paid fallback
   or change of route after an ambiguous response.
3. Show the result privately. The user can discard, edit or explicitly
   share advisory text with members under their own identity. Preserve
   the provider, model and reviewed revision as declared context. Recheck
   rights and freshness before accepting a new share. A shared advisory
   can never cast a vote, modify a branch or satisfy a required check.

For a local provider tool, invoke the user's installed client from an
empty working directory. Pass review data on stdin. Keep secrets out
of arguments and diagnostics. Exclude project instructions, arbitrary
tools and repository credentials. If a client cannot enforce the selected
mode, explain the limitation and offer an explicit user-operated handoff.
Do not extract login tokens or emulate a subscription endpoint.

The first-party references describe [Codex noninteractive execution](https://developers.openai.com/codex/noninteractive/),
[Antigravity headless mode](https://antigravity.google/docs/cli/headless/)
and [Claude Code print mode](https://code.claude.com/docs/en/headless).
Keep Claude sign-in in the unmodified tool as described in
[Anthropic’s credential rules](https://code.claude.com/docs/en/legal-and-compliance).
Authentication and account eligibility belong to each user and provider.

For API use, make a separate, deliberate selection of the provider's
documented [OpenAI Responses](https://developers.openai.com/api/reference/resources/responses/methods/create/),
[Gemini text generation](https://ai.google.dev/gemini-api/docs/text-generation)
or [Anthropic Messages](https://platform.claude.com/docs/en/api/messages/create)
interface. Validate results as bounded text. Use local stand-ins to
exercise all six combinations without submitting repository data.
