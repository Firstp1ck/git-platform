# Asking for a review on a specific change

A reviewer can [choose a direct API or a provider’s own signed-in tool](github-research/firstpick-feedback.md#f5-choosing-a-review-agent).
An owner decides which routes the repository offers. A reviewer decides
which change to send and which advice to share with members. No provider
request originates on the Git host.

## What the reviewer sees

Open **Review and merge** and expand **Ask a review agent**. A member
can read shared advice without configuring an account with a provider.
Show the provider, route, model, sponsor, time, base, head and whether
the advice still applies. A pull request that was closed and reopened
has a new generation, even if neither branch moved. Label earlier advice
as historical and keep it available if a branch disappears. An entry
applies only to an open PR with a confirmed current comparison matching
its generation, base_oid and head_oid. Closed and merged PRs always
show historical advice. While refreshing, withhold any current label.

A member with collaboration rights can select an enabled provider and
route, enter a model identifier and copy a local preview command. Include
the host, repository ID, PR number and versioned inputs. Show where
charges may apply and what the command reads. Never put credentials,
diff text or provider responses into a command argument or URL. On a
phone wrap long names and present the copy action before older results.
With no enabled routes, explain who can enable them. If the server lacks
review agent support, keep human review and merging available.

The preview runs on the reviewer's machine. Show the exact instructions,
paths and patch text, every omitted file and reason, destination,
provider, model and access method. Treat path names and patch text as
untrusted data. Use JSON string escaping for terminal control characters.
No default provider, automated retry, cross-provider fallback, or implicit
share. A user who confirms a stale preview must see what changed and
generate a new one.

## Choosing a route

| Provider | Direct API | Signed-in tool |
| --- | --- | --- |
| OpenAI | [Responses](https://developers.openai.com/api/reference/resources/responses/methods/create/) | [Codex](https://developers.openai.com/codex/noninteractive/) |
| Google | [Gemini text generation](https://ai.google.dev/gemini-api/docs/text-generation) | [Antigravity](https://antigravity.google/docs/cli/headless/) |
| Anthropic | [Messages](https://platform.claude.com/docs/en/api/messages/create) | [Claude Code](https://code.claude.com/docs/en/headless) |

Use the API route only with the user's provider-specific API key supplied
locally for that invocation. Pin each HTTPS service and endpoint in the
client. No configurable URL, proxy, redirect, cookies, tool definitions,
remote file fetch, shell execution or credentials borrowed from a provider
application. Reject malformed, truncated, refused or non-text results.
Bound the request duration and response bytes. Report a timeout after
transmission as an unknown billing outcome. Keep provider response bodies
and authorization fields out of diagnostics.

The subscription route uses the provider's unmodified tool and personal
sign-in. Never read or cache a login token. The user's provider account
determines access and billing. Review [Anthropic’s credential rules](https://code.claude.com/docs/en/legal-and-compliance)
before changing the Claude Code route. A mode that requires an API key
cannot serve as a subscription route. The presence of a client on PATH
does not demonstrate subscription eligibility.

Keep repository configuration, Git credentials and unrelated API keys
away from the provider tool. Never invoke an executable selected by
repository data. Use the explicit handoff described below. Give the
reviewer the verified request to paste into their own provider session,
explain what to disable and offer an explicit import of the resulting
text. Label a handoff as user-operated and never claim the client verified
the provider, the user's entitlement or the model that generated the text.

## Authority and revision checks

Use the same member read and collaboration checks as discussion files.
Make all routes disabled initially. Operator limits and the repository
owner's versioned settings both apply. Keep authorization separate from
the declared-contribution policy and from the runner. Treat each reviewer
as the author of their shared advice. Keep it out of merge requirements,
approval counts, checks, events, public summaries, feeds and notifications.

Resolve the comparison under the current review generation. Use existing
Git patch rules and the exact base and head OIDs. Never pass the bare
repository, host paths, URLs, credentials, PR discussion, unrelated
metadata or a working directory to the model. Bound the number and total
size of files. Skip binary, unsupported and oversized patches explicitly.
An empty selection cannot be submitted. Preserve the order of included
and omitted paths. Pin the exact byte representation with SHA-256.

Bind the confirmation to the host, acting account, repository, audience
generation, policy, PR number, generation, both tips, provider, route,
model and complete request bytes. Recompute and reauthorize immediately
before contact. Recheck the original action after any explicit retry.
Authorization at dispatch cannot recall data the provider already received.

Advice remains private until the user shares a reviewed text body.
Sharing rechecks access, policy and pins and uses the ordinary write
receipt rules. A lost acknowledgment is retried with the same UUID on
the host. It must never trigger another model invocation. Display
plain text, advisory status and the reviewer's declared provenance.
Preserve the entered text across transient failures and clear private
data on loss of access.

## Verification boundary

Exercise all six choices with synthetic changes. The root test uses
temporary loopback TLS receivers and captures handoffs on stdout.
Only test code substitutes local resolution and supplies a temporary CA
through SSL_CERT_FILE. Never provide an endpoint override in the product. Assert exact
request bytes, headers, one confirmed attempt, private output, receipt
replay and suppression after account, policy or revision changes.
Each failure fixture supplies an HTTP status (default 200), optional
headers and either a JSON response or raw UTF-8 text. For each case
verify one request, an empty reserved file, the charge warning and
the expected error code. CLI tests also exercise deadlines, bounded
diagnostics, inert text and output errors.
Verify that sharing advice makes no change to the
existing review decision, check results or branch. Do not use live
credentials, public receivers or paid requests in acceptance tests.

## Service contract

Use R = /api/v1/repos/{id}, P = R/pulls/{number}. Preserve existing
responses. Routes are openai-api, openai-codex, google-api,
google-antigravity, anthropic-api and anthropic-claude-code.
GIT_PLATFORM_REVIEW_ROUTES is an operator allowlist of comma-separated
route names. Unset or empty allows none. Reject duplicate or unknown names at startup. This setting
controls the host's review workflow. It cannot prevent a person who can
already read a repository from sharing their own copy independently.

- GET R/advice-policy returns {version,available,enabled}. All members
  may read. Version starts at zero. Return sorted distinct arrays of
  operator choices and saved owner choices. Only their intersection may
  be used. Never silently switch a previously selected route.
- POST R/advice-policy takes {version,routes,request_id}. Require an
  unrestricted owner. Use string fields. The empty string disables all
  routes. Otherwise accept a comma-separated subset of current choices.
  After owner authorization, envelope validation and receipt replay,
  reject unknown route names, duplicates, whitespace or malformed
  versions with 400 invalid_input. Check version, then check that all
  proposed routes remain available, then check for a no-op. A stale
  version or unavailable choice gets 409 policy_changed, even if the
  saved list is unchanged. Allow clearing obsolete choices. Increment
  and audit actual changes, return {ok:true}.
- GET P/advice-preview requires collaboration rights. It takes route,
  model, version, generation, base_oid and head_oid. Model must match
  [A-Za-z0-9][A-Za-z0-9._-]{0,99}. Use a fixed instruction with the
  exact wording in the [fixture](fixtures/advice.json). No arbitrary
  instructions, endpoint, file selection or local context. Return
  {protocol,repo_id,number,actor,visibility,visibility_version,version,generation,
  base_oid,head_oid,route,model,instruction,files,omitted}. IDs and
  versions are integers in responses. Require protocol 1 for this exact
  prompt and the adapters below. Files contains {path,patch} for
  each selected patch. Omitted contains {path,reason} for every other
  path. Never send the omitted entries to a provider.
- GET P/advice lists shared entries for members. Use the existing
  exclusive before cursor, 25 items newest first, {items,next}. Use
  null for next on the final page. A smaller page keeps fully escaped
  16,000-character answers under the CLI's 8 MiB limit. Each item
  contains {id,author,route,model,generation,base_oid,head_oid,body,created_at}.
  Entries remain readable as historical records when policy changes.
- POST P/advice takes the preview query fields plus actor, visibility_version,
  body and request_id, all strings. Require current collaboration rights,
  a nonblank body of at most 16,000 characters and an enabled route.
  Bind the declared route and model to the sponsor and immutable
  revision. No claim that a model authenticated or authored the text.
  Compare actor to the current authenticated username under the same
  transaction as authorization, before receipt lookup. On mismatch return
  409 actor_changed. Never use this field to select an identity. Include
  it in the receipt fingerprint. Return {id}. Exact authorized replay
  precedes policy and tip checks.
  The host stores only the shared text and attribution. Keep the prompt,
  API credentials and unshared response off the host's persistent storage.

Follow [Run permissions and parameter syntax](runs.md#authority-and-lifetime)
including scoped token ceilings, membership, canonical UUIDs and timestamps.
Accept version and visibility_version as nonnegative decimal strings up to
18 digits, generation as positive, without leading zeroes. Reject repeated
keys, route names, unknown fields and whitespace in CSV. All successful
responses use 200. Audit a changed policy with action "Update advice policy"
and the new decimal version as subject. No event or shared advice body goes
in the audit log.

Check permissions before private lookups and again after Git reads.
Apply existing denial and receipt errors. Reject invalid fields with
400 invalid_input. After authorization, replay and validation check
policy version, enabled route (403 advice_disabled), audience on share
(409 visibility_changed), then open PR, generation and tips (409
revision_changed, or comparison_unavailable for missing refs or ancestry).
Reject transient visibility changes in a preview with 503 service_unavailable.
For a preview or first share hold the existing repository writer lock
across the two SQL snapshots and intervening Git reads, as for a review
summary. Recheck access, visibility version, policy, open state, review
generation and pins before returning a preview or saving advice. Check
current rights and SQL state even if Git failed before reporting the
comparison error. A close and reopen invalidates the old generation at
unchanged tips. Return an authorized saved receipt without waiting for a
Git writer. On a miss, repeat authorization and receipt lookup under the
writer lock before comparing tips. No Git I/O inside SQL.
Protect immutable entries and ownership in the additive migration. Guard
reversal after policy or advice writes, including policy receipts with
no changed row. Preserve all earlier triggers. In 0011 enforce a current
policy version that advances by one per edit, distinct known routes,
valid model names, positive generation, two 40-character lowercase
hexadecimal OIDs and a nonblank body of at most 16,000 code points.
Forbid replacement, reassignment, update and deletion of advice and
its receipts, including conflicts on either unique key.

Resolve the changed paths once in the existing Git order. Examine up
to 20 patches against immutable commits using the same literal paths and
file kinds as the review UI. Apply a 10-second shared Git deadline.
The initial budget is 64 KiB of UTF-8 for the compact sorted-key JSON files array,
including brackets. Skip entire patches when necessary. Use binary,
unsupported, too_large, budget or file_limit as the omission reason.
The file_limit reason applies to every path after the first 20. Return
413 limit_exceeded if the whole comparison exceeds the current 500-path
bound. A valid preview can be entirely omitted. In that case show the
omissions and disable sending and handoff. Sharing records a member's
own declaration and requires no evidence of provider contact. Allow
manual review as usual. Reject non-UTF-8 paths as in Files. Use 413
limit_exceeded if an encoded preview including omitted paths exceeds
8 MiB. A timeout fails the entire preview with 503 service_unavailable.

## CLI flow

Use `gp advice policy R` and `gp advice set-policy R --version V --routes CSV`.
Support the ordinary --request-id option on set-policy. Replaying a
policy write checks current owner authority before the saved receipt,
including when the operator has removed one of the routes since the write.
Use `gp advice list R N [--before ID]` to read advice. The three remaining
commands share the same positional R N and required flags `--route ROUTE
--model MODEL --version V --generation G --base-oid BASE --head-oid HEAD`.

- `gp advice preview` reads the authorized preview and displays it with
  the trusted host origin, route destination, warning and confirmation
  digest. Copying this command is the only web-to-terminal handoff.
  The printed run and share commands set that same origin and unset
  the competing origin variable for each invocation. They use the
  absolute paths of the preview interpreter and script so changing
  directories cannot select a different client.
- `gp advice run --confirm SHA256` fetches a fresh preview and refuses a
  mismatch before reading any provider credential or printing
  handoff content. For a user-operated tool require an additional
  `--handoff` and clearly identify the output as input for that tool.
  Show the API hostname and possible charge before a direct send. A
  handoff only exports the prompt. No result is published. Never fall
  back to a different provider, payment method or handoff.
  Require `--output FILE` for a direct API and forbid it for handoffs.
- `gp advice share --origin ORIGIN --actor USER --visibility-version V --body-file FILE [--sha256 SHA256] [--request-id UUID]`
  reads reviewed UTF-8 text from a regular file without following
  symlinks. Require --body-file. Use - for noninteractive stdin.
  Read at most 64,001 bytes with a 30-second deadline. Reject more
  than 64,000 bytes. Preserve exact text including final newline.
  Report the digest of those bytes. Accept --sha256 on first share,
  require it whenever --request-id is supplied, and verify any supplied
  digest before transmission.
  Require the same trusted canonical origin and actor from preview on
  every attempt. Reject a different configured origin locally with exit 2
  and confirmation_changed before reading the file or making a request.
  Never use --origin to choose the destination. Send actor to the host
  for comparison. On actor_changed stop and explain how to restore the
  original account. Include both values in the retry instructions.
  Share cannot contact a provider.

Use lowercase SHA-256 of compact recursively sorted JSON encoded as UTF-8,
with non-ASCII characters unescaped and no trailing newline. Hash the
object {origin,preview}, where preview is the entire validated response.
The route selects one immutable adapter. Any change to its outbound
format requires a new preview protocol version. Send only the instruction
and compact files array, separated by one newline, as the user prompt.
Use the specified model. Keep the provider's additional system prompts,
billing and storage choices distinct from the bytes the client supplies.

## What leaves the reviewer's machine

For the three direct APIs gp makes one HTTPS POST on port 443. Use
OpenSSL's default trust paths, hostname verification and a fixed
service host independent of the Git host. Read only the named API
variable after validating the fresh preview. Keys are opaque printable
ASCII without spaces, one through 4096 bytes. Never put a key in a URL.
Use application/json, the compact encoding above and an 8192-token output
budget. The [test requests](fixtures/advice.json) specify the body
construction and representative successful responses. Replace PROMPT
with the single prompt string and MODEL with the selected model.

| Route | Request | Authentication | Required result |
| --- | --- | --- | --- |
| openai-api | [POST api.openai.com/v1/responses](https://developers.openai.com/api/reference/resources/responses/methods/create/) | OPENAI_API_KEY as a Bearer token | completed response with one completed assistant message containing output_text |
| google-api | [POST generativelanguage.googleapis.com/v1beta/models/MODEL:generateContent](https://ai.google.dev/api/generate-content) | GEMINI_API_KEY in x-goog-api-key | exactly one STOP candidate with model content and text parts |
| anthropic-api | [POST api.anthropic.com/v1/messages](https://platform.claude.com/docs/en/api/messages/create) | ANTHROPIC_API_KEY in x-api-key and anthropic-version 2023-06-01 | assistant message with end_turn and text blocks |

Accept HTTP 200 JSON only. Enforce a 300-second wall clock limit including
DNS, connection, TLS and read. Give the Git host its own existing CLI
deadline. Bound provider responses to 1 MiB, refuse compressed content
and ignore extra metadata. Allow finite JSON decimals in provider
metadata. Reject duplicate keys at any depth, NaN, infinities and
numeric overflow. Keep the host's integer-only JSON parser unchanged.
Reject tool calls, partial
results, blocked prompts and empty answers. Ignore separate OpenAI
reasoning items, Google thought parts and Anthropic thinking blocks.
Concatenate visible text in order without intermediate separators.
The 8192-token budget includes [OpenAI reasoning tokens](https://developers.openai.com/api/reference/resources/responses/methods/create/).
It limits potential cost and cannot guarantee completion. Return exit 3
provider_incomplete on OpenAI incomplete, [Google MAX_TOKENS](https://aistudio.google.com/api-reference/generate-content)
or [Anthropic max_tokens](https://platform.claude.com/docs/en/build-with-claude/handling-stop-reasons).
Keep complete nonblank UTF-8 answers without NULs up to the response
bound. Warn when text exceeds 16,000 characters. Apply that limit only
when sharing, so the reviewer can shorten the answer locally.
On any failure after possible dispatch, print warnings.charged on
stderr before the final error, including in JSON mode. Never retry
automatically, including on 429 or 5xx.
Do not imply that a provider discards the request after processing.

Show the API warning and output budget before confirmation, including
the additional Google warning on google-api. [Google's terms](https://aistudio.google.com/docs/terms)
distinguish paid and unpaid services and include regional exceptions
for the EEA, Switzerland and the UK. Do not infer eligibility, location
or data use from the key.

For subscription access, let the reviewer start their own signed-in
Codex, Antigravity or Claude Code session. Give them the exact prompt
after confirmation with the selected tool, model and privacy instructions
on stderr. In this version all three tools use this explicit handoff.
The reviewer chooses an empty workspace, checks the account and model,
turns off tools, extensions and unrelated context, and supplies the prompt
as data. Stop if the selected session cannot meet those restrictions.
Do not run a shell, discover an executable from PATH, change accounts
or claim the model ran when preparing that input. Provide a separate
recipe per tool for using the request and bringing the response back.
The user can save or edit the answer, then share the resulting text
through --body-file. No subscription data is read by gp. A user-operated
handoff has no automatic completion, timeout or cost guarantee.
Start without OPENAI_API_KEY, CODEX_API_KEY, GEMINI_API_KEY, GOOGLE_API_KEY,
ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN, Git host credentials or
provider overrides in that session. An [approved API key in Claude Code](https://code.claude.com/docs/en/authentication)
can change how the session is billed. Use the fixture recipes per tool.
The CLI prints the relevant warnings and recipe verbatim on stderr.
For preview and run use warnings.api plus warnings.google-api when
applicable, or warnings.handoff for a tool. Add the route recipe and
warnings.share when exporting a prompt.
Show the same choices and risks in the browser without exposing keys.

## CLI results and failures

For direct APIs, validate the fresh preview and local arguments, check
the API credential, reserve the output path, print the disclosure and
then send. Open the parent directory without traversing symlinks and
check its descriptor. The caller must own it and neither group nor others
may write to it. Create a regular file relative to that descriptor with
O_CREAT, O_EXCL and O_NOFOLLOW at mode 0600. Reject stdout destinations
and existing files. Keep the output descriptor open. Save the
complete UTF-8 answer without adding a newline, flush and fsync before
printing success. Keep the reservation on an uncertain or failed send.
An empty file is not proof of success. On a local write failure report
exit 3 output_failed and warn that the result may be partial. A broken
stdout cannot erase a saved answer. Refuse a second run with the same
path before dispatch. Choosing another path can incur another charge.

Print a disclosure warning on stderr before showing the preview and
before sending or exporting. Keep JSON stdout usable. With --json,
preview returns {origin,preview,sha256}, run returns {route,model,sha256,
kind,text} with kind answer or handoff. The handoff text is exactly the
prompt. The other commands preserve API responses. In human mode,
print escaped provider answers and show the raw handoff prompt only
when redirected, with no added newline. In a terminal show a safe
representation and explain how to retrieve the exact text. Preserve
JSON escapes when rendering untrusted control characters. Include the
confirmation digest and full share inputs in preview instructions.

Use --handoff exactly for subscription routes. Reject a missing or
unexpected flag, an invalid digest, invalid file, absent API credential
or changed confirmation with exit 2 before disclosure. Use local codes
usage for invalid input and confirmation_changed for a digest or origin mismatch.
For an entirely omitted preview run returns exit 2 with nothing_to_review.
Use exit 3 with provider_unavailable for transport, timeout and
non-200 responses, provider_incomplete for the output limits above,
and invalid_response for other invalid 200 responses.
Handle host errors as usual. Never send a request to a provider from
preview, list, policy, set-policy or share. On run there is only one fresh
host preview. Check every returned field, including instruction, echoed
pins, model, route, file kinds, unique paths, size limits and format,
before computing the digest or sending. Reject unknown preview fields.

## UI and compatibility

On 404 not_found from advice-policy show a section-level unavailable
notice. Keep existing subscriptions, contribution policy, delivery
history and human reviews usable. On this code give human CLI users
a hint that the server may lack support. Preserve JSON codes and exit status.
Do not interpret repository_not_found as a version mismatch. Handle
403 advice_disabled as an unavailable route, refresh the policy and
preserve unrelated work. Only a confirmed permission loss should
disable other controls. On 409 policy_changed keep the owner's edits
visible for comparison and require a fresh confirmation.

Add owner controls to Settings → Integrations. Show operator availability
and saved choices separately. Allow a user to clear obsolete choices.
Group route choices by provider. Explain who pays and which steps are
manual. Confirm changes, refresh on stale policy, and preserve unsaved
edits across transient failures. Members use Review and merge to read
advice and prepare a command. Show a member-only advisory label, the
declaring author and reviewed tips. Use an independent cursor for older
advice. Do not expose a member request or a copied command to a visitor.
Hide preparation on closed, merged or unreadable comparisons, including
while refreshing. A disabled route, missing API or empty comparison must
leave human review available. A read-only member may view earlier entries.
Keep provider output and credentials out of web forms, URLs and storage.

Generate a copyable Linux shell command using the configured web origin
and `python3.13 cli/gp.py advice preview` from the trusted installation
directory. Warn against running a script in the checkout under review.
Use the actual page origin. For loopback use the Linux prefix
`env -u GIT_PLATFORM_HTTPS_ORIGIN GIT_PLATFORM_URL='http://127.0.0.1:8000'`
with the actual port, restoring :80 if implicit. For a trusted HTTPS DNS
origin use `env -u GIT_PLATFORM_URL GIT_PLATFORM_HTTPS_ORIGIN='https://git.example.org'`
with its actual normalized host and nondefault port. Never set the
other variable to an empty string. On unsupported origins, including
HTTP localhost, withhold the command and explain how to reopen the
canonical loopback or HTTPS address. Never rewrite the origin silently.
Validate every interpolated value and quote it as one argument.
Never copy an executable command supplied by an API response.
Offer a selectable fallback on clipboard failure. Clear the command on
access, policy, model, route, tips or generation changes. Never transfer
an account secret between the browser and CLI. The CLI preview identifies
its own signed-in user and binds that identity to confirmation.
