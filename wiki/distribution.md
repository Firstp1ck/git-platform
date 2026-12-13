# Attachments, tags, releases and packages

A reviewer can open a recording attached to an issue or pull request. A user
installing a package can identify who published it and which source
revision they chose. Someone looking for a Git tag can go straight to
it, even when nobody has written release notes.

These workflows follow [developer examples 6, 8 and 9](github-research/developer-perspectives.md)
and [Firstpick’s request F8](github-research/firstpick-feedback.md#f8-finding-tags-and-releases).
An inaccessible download must never produce an empty release list or a
file that looks complete. A recorded source commit is a publisher’s
statement. It does not prove that an artifact was built from that commit.

## Boundaries

Extend the existing Django host, web application and CLI. Keep existing
discussion, repository and credential responses compatible. R means
/api/v1/repos/{id}. Use the [identity](identity.md), [collaboration](collaboration.md)
and [review](landing.md) authorization, errors, string inputs and UUID
receipts. All successful requests below return 200. The [examples](fixtures/distribution.json)
illustrate each new shape. A page is {items,next}, newest numeric ID
first, 50 rows with an optional exclusive before ID and null at the end.
Reject unknown or repeated fields and unexpected query strings.

| Operation | Required access |
| --- | --- |
| Read tags, releases, packages and their downloads | Current repository read access, including guests on public repositories |
| Read a discussion attachment or its metadata | Current membership, including a repository read token |
| Add a discussion attachment | can_collaborate |
| Publish a release, add an asset or publish a package | can_push with a session or unrestricted account token |
| Read or publish packages using a dedicated credential | Only the package operations for its named repository and current grant |

Use existing access checks for every operation, including content and
receipt replay. A public visitor cannot access discussion attachments.
Return 401 auth_required for guests and 403 forbidden for signed-in
visitors before looking up the parent. Keep private repository denial
unchanged. Never include attachment details, counts or URLs in the
public discussion, activity or inbox. Explain that the surrounding text
may become public. Visibility changes apply to published downloads.
Update web and CLI publication warnings to name packages, releases,
assets and retained copies. Keep private discussion files member-only.

Use numeric IDs in paths, UTC timestamps, 40 lowercase hex characters
for Git IDs and 64 for SHA-256. Use 404 not_found for a missing object
inside the authorized repository. Scope every child lookup to its
complete parent chain. Use 409 publication_exists for a duplicate
publication or asset name. Never replace existing bytes.

## Storing files and retrying transfers

Keep immutable bytes in a separate SQLite table. List queries read
metadata only. Commit the bytes, parent links, metadata, audit for
publications and receipt in one IMMEDIATE transaction. Use real foreign
keys and guard repository ownership, identity, uniqueness, target kind
and immutability in SQL. Store no filesystem path from an upload.
Migration 0008 is additive. Test clean reverse and reapply. Refuse reverse
before any destructive step when distribution data or package credentials
exist. Stop the host and queue before the existing offline backup and
restore procedure. Verify restored hashes and reconcile credentials.

Use a single binary POST for each file with Content-Type
application/octet-stream and X-Upload-Metadata containing one UTF-8
JSON object encoded as unpadded base64url. Limit this header to 4,096
ASCII bytes. Every value is a string. Include request_id, filename,
size (decimal bytes with no leading zero), sha256 and the operation’s
extra fields below. The header carries no secret. Do not log it.
Reject content encodings and malformed metadata with 400 invalid_input.
Verify actual bytes against both supplied fields. Use 400 digest_mismatch
for size or hash disagreement. Allow files from 1 byte through 16 MiB.
Allow at most 1 GiB and 4,096 files per repository and 128 MiB of
discussion uploads per contributor per repository. Count only files
whose removed_at is null for all three quotas. Return 413
limit_exceeded for excess size, count or quota. Check quotas under
the write lock. Use 503 service_unavailable for storage failures.

Limit filenames to a full match of [A-Za-z0-9][A-Za-z0-9._ -]{0,119}
without trailing space or dot. Show the proposed name before submitting.
Preserve case. Only four URL patterns allow binary POSTs, namely
R/issues/{number}/attachments, R/pulls/{number}/attachments,
R/releases/{id}/assets and R/packages. Apply the 16 MiB middleware
limit only to octet-stream POSTs on those exact paths.
Keep the 1 MiB JSON limit everywhere else in the API and the existing
Git limit. Waitress buffers requests before application authentication.
Authorize before reading the request stream. Require a positive WSGI
content length equal to the declared size, including after Waitress
decodes a chunked upload. A missing, malformed or zero length in either
field gives 400 invalid_input. Reject either length over 16 MiB with
413 limit_exceeded. Read at most 16 MiB plus one byte, even if an
upstream supplied an incorrect length. Reject overflow with 413 and
any other disagreement with 400 digest_mismatch.
Compute hashes outside the SQL write lock. Reauthorize before receipt
lookup, then replay before checking mutable state, conflicts and quotas.
Use the existing author and UUID uniqueness across operations. Bind
receipts to endpoint and canonical fields including the verified digest.
On success return the immutable ID as {id}. Resubmission of different
verified bytes with the same key yields 409 request_id_conflict. After
an uncertain result offer explicit retry of the original bytes, fields
and UUID. Do not retry automatically or silently replace an upload.

File metadata is {id,filename,size,sha256,media,author,created_at,removed_at}.
The final field is null for an active file or a UTC withdrawal timestamp.
Use media png, jpeg, webm, mp4 or other based on the file signature,
independent of extension. Never interpret HTML or SVG. For a content
GET return only verified bytes, application/octet-stream, an attachment
disposition with quoted filename, Content-Length, X-Content-SHA256,
nosniff and no-store. No redirects or public file URLs. Read the
authorized record, verify length and digest and recheck current access
before responding. Use 503 service_unavailable on missing or damaged
storage behind existing metadata. Errors are JSON. Clients compare
length and digest with the expected metadata and response headers,
reject incomplete bodies, and bound reads even when length is wrong.
Use 60-second transfer deadlines in both clients, including any CLI
alarm. Keep the existing timeouts on ordinary JSON operations.

### Withdraw a file

With the application and queue stopped, an operator runs
`python manage.py remove_file REPO_ID FILE_ID --sha256 HEX`. Use the
numeric file ID from metadata, including the nested file ID for a
package. Require the exact digest and repository. Reject a mismatch or
unknown ID without changing anything. Repeating a matching withdrawal
succeeds without a second event. This is an offline action only.

In one transaction mark removed_at once, delete the bytes and record
the operator action Withdraw file with null actor and the decimal file
ID as subject. Enforce the one-way transition in SQL. Prevent changing
other fields, replacing content or restoring bytes to a withdrawn ID.
A failed withdrawal must leave the original file and quotas intact.
Keep metadata, original receipts and uniqueness reservations. Replaying
a successful upload can only return the original ID.

After normal authorization, content GET on a withdrawn file returns
410 file_removed. Metadata, discussion and publication remain readable
under the existing rules. An active file with missing bytes is a storage
error. Mark withdrawn files in both clients, suppress preview and download
controls and handle withdrawal during transfer without saving partial
data. Show file ID and checksum to identify the file for the operator.
Explain that metadata and previous downloads remain. A rollback can
restore the bytes. Reconcile withdrawals before reopening a backup.
This operation frees logical quota and SQLite pages for reuse. It does
not guarantee secure erasure or a smaller database file.

## Discussion files

A discussion root D is R/issues/{number} or R/pulls/{number}. Save the
description or message first. Attach files to an existing target so a
failed upload never creates a duplicate comment. The picker becomes
available after that save. Keep the text and file operations separate.

- GET D/attachments returns a page across this discussion. Each file
  adds {target,target_id}. For issue or pull use the root number.
  For issue_comment, comment (general PR comment), thread or reply use
  the saved message ID. Check reply through thread through pull. Keep
  original revision details on the existing message. Preserve uploader
  attribution independently from message author.
- POST D/attachments takes target and target_id in the file metadata.
- GET D/attachments/{id}/content downloads the authorized file.

## Tags and published source

Git push manages tags. Read exact refs/tags/ names, including slash names,
without treating a name as a revision expression. Use Git ref validation,
a 1,024-byte UTF-8 limit and the existing unsupported-name error.
A Tag is {name,oid,kind,target_kind,commit,release_id}. Kind is tag,
commit, tree or blob. Peel annotated tags recursively. Target kind is
commit, tree or blob. Commit is the peeled commit ID or null. Use the
raw ref OID to identify the tag even after a change of annotation.
Release ID is null unless the published tag name and raw OID both match.
A fork copies Git tags only. Releases, assets, discussion files, packages
and credentials remain in the original repository.

- GET R/branch?name=NAME returns {name,oid} for one exact branch head
  or 404 ref_not_found. Use this to pin package source even when a full
  listing overflows or contains unsupported filenames. A same-named tag
  has no effect on the selected branch. This read also serves automated
  PR previews and accepts the branch browser's 4,096 UTF-8 bytes.
  Package uploads retain their separate 1,024-byte limit.
- GET R/tags returns {items}, ordered by raw name bytes, maximum 1,000.
  On overflow return 413 and offer exact lookup, which still works.
- GET R/tag?name=NAME returns one Tag or 404 ref_not_found.
- GET R/tag/tree and R/tag/blob require name, oid (raw) and path.
  Return the existing tree and blob shapes including peeled commit as
  oid. Empty path means root for trees. Resolve only the selected tag.
  Missing names give 404 ref_not_found, a moved tag gives 409
  revision_changed and a noncommit target gives 409 source_unavailable.
  Keep noncommit tags inspectable. Do not substitute a same-named branch.

Use the shared repository writer lock and Git deadline for source
checks. Never hold SQL while waiting for Git. Check the actor and
visibility version before and after mixed reads and writes as for
review summaries. Reject an intervening visibility change with 503
after a current access check. Source publication requires an exact
existing ref and expected raw OID. Follow the tag errors above for
branches too. Save the source as {kind,name,oid,commit}, where kind is
branch or tag. Detail reads add a top-level source_state of current,
moved or missing. An operational Git error must never mean missing.
Keep downloads available independently of ref movement or deletion.
No new hidden Git refs or guarantee of future source retention.

## Releases and generic packages

Every release, release asset and package POST requires visibility set
to private or public. Use the value the user confirmed. Include it in
the receipt fingerprint. An authorized replay of the original request
returns its receipt even after an audience change. For a new operation
check visibility before source or duplicate checks and again in the
final transaction. If the current value differs, return 409
visibility_changed without publishing. A private interval that ends
during the operation still triggers the visibility version rule above.
A subsequent owner decision to publish the whole repository includes
its existing release assets and packages. Warn about this at both steps.

- GET R/releases returns a page of {id,title,source,author,created_at}.
  GET R/releases/{id} adds notes and source_state. POST R/releases uses
  ordinary JSON {tag,oid,title,notes,visibility,request_id}. Require a nonblank
  title up to 200 code points, plain notes up to 16,000 and one release
  per repository and tag name. Publish notes first, then add files
  independently. Preserve the original release if the tag moves.
- GET R/releases/{id}/assets returns a page of files. POST to the same
  path takes binary metadata plus visibility. Enforce unique
  filenames within the release. GET R/releases/{id}/assets/{asset}/content
  serves the selected file.
- GET R/packages returns a page of {id,name,version,source,file,author,
  created_at}. Each generic package version has one immutable file.
  GET R/packages/{id} and GET R/package?name=NAME&version=VERSION
  add source_state. POST R/packages takes binary metadata with extra
  fields name, version, kind, ref (source name), oid and visibility. Name and version
  each match [a-z0-9][a-z0-9._-]{0,63}. Enforce uniqueness on repository,
  name and version. GET R/packages/{id}/content serves its bytes.

## Package credentials

Keep the original read, write and account credential types unchanged.
Dedicated credentials are bearer-only, use a separate table and a
distinct pkg_ prefix followed by 43 random base64url characters. Store
only the digest. Recognize them only on the package routes above. Never
grant Git, tag browsing, release, attachment or account access with one.
Use 401 invalid_credentials on other endpoints. Require current active
membership even for public packages. Hide other repositories with 404
repository_not_found. Download permission grants package GET only.
Publish adds package POST only while the issuer still has can_push.
Revalidate secret, scope and grant inside every transaction including
the final commit and replay. No role fallback from invalid credentials.

Mirror the existing account-token contract with GET/POST
/account/package-tokens and POST /account/package-tokens/{id}/revoke.
Use the same fields, pagination, session password confirmation, CSRF,
throttling and single disclosure. Use scope download or publish.
Keep the session-only issuance and revocation rules. Unrestricted
account tokens can list metadata. Reserve issuance IDs across both
credential families, including after revocation. Limit active package
tokens separately to 100 per account. Allow listing and revocation after
losing repository access. Include both families in recovery and the
operator revoke_token command. A logged-out access denial or database
restore must never silently expand credential authority.

## Transfer details for both clients

- For an attachment or release asset, GET the content path without its
  final /content to read the single metadata record. For a package use
  GET R/packages/{id}. The package ID selects the download. Its nested
  file has a separate ID. The release POST returns the release ID.
  Attachment and asset POSTs return file IDs. Package POST returns the
  package ID. All four use the same {id} envelope.
- Use positive decimal IDs up to 18 digits. Numeric fields in responses
  are JSON integers. For a root attachment the target string is issue
  or pull, matching D. Use 400 invalid_input for an incompatible target
  type and 404 not_found for an absent or unrelated target ID. Permit
  duplicate filenames on discussions. Compare release asset names
  case-sensitively. Metadata names must be unique JSON keys.
- Encode non-ASCII metadata as UTF-8, without JSON ASCII escaping, so a
  1,024-byte source name fits the header. Apply that limit to both
  kinds of publication source. Use 400 invalid_input for invalid names
  or unsupported UTF-8. The branch browser keeps its existing limits.
  Require exact branch or tag names, including case and slashes.
- Use the signature bytes 89504e470d0a1a0a for PNG, ffd8ff for JPEG,
  1a45dfa3 for a potential WebM container and the ASCII bytes ftyp at
  offset four for potential MP4. These are preview hints only. Always
  provide download if the browser cannot decode a preview. Only use
  image/png, image/jpeg, video/webm and video/mp4 in media elements.
- Keep repository write and read tokens out of publication writes.
  Use 403 forbidden for insufficient rights inside a visible repository.
  A package token without current membership gets 404 repository_not_found,
  even if the target is public. Require writer access to issue publish
  credentials and membership for download. Revoke by family and ID.
  With a valid user session and CSRF check the password for either action.
  Keep the existing token error and throttle order. A package credential
  never authorizes account access.
- Audit release creation, asset addition and package publication with
  the actions Publish release, Add release asset and Publish package
  respectively. Use the decimal ID from the response as subject, namely
  the release ID, asset file ID or package ID. The internal Receipt
  primary key stays private. No file bytes,
  unpublished ref names, filenames or credentials belong in the audit.
  Apply the existing visibility version check to publication metadata
  and bytes. Replays need current authority, even if the source has moved.

## Web workflow

Use the existing repository header. Put **Tags**, **Releases** and
**Packages** at the same level. At narrow widths put each in More and
show the active page. Keep back navigation, keyboard order, safe login
returns and focus after a failed submit. Use these paths under /repos/{id}.

| Page | What the user can do |
| --- | --- |
| /tags | Find an exact name, see annotated and lightweight tags, open source and follow a matching release. |
| /tags?name=NAME | Inspect the tag. Use oid, path and view=tree or blob for source navigation. Preserve the pinned raw OID until the user refreshes the tag. |
| /releases and /releases/{id} | Read notes and provenance, browse and download assets. Writers can add an asset to a saved release. |
| /releases/new | Select or enter an exact tag, review its ID, enter title and notes and confirm publication. |
| /packages and /packages/{id} | Resolve an exact name and version, inspect source, copy the checksum and download. |
| /packages/new | Choose branch or tag, pin the ref and review the name, version, file, source and audience before publishing. |

Use before for paginated lists, assetBefore on release detail and
packageBefore for the independent package credential list on Account.
Account uses `tokens=repository` or `tokens=package` to keep the selected
list across reloads and history navigation. Links with only
`packageBefore` select package tokens. Keep the current token type while
an issuance is unconfirmed or a one-time credential is on screen.
Use Newest and Older. Show a distinct empty state, access error, stale
source warning and retry for network failure. A moved tag must not
silently redirect an old release to different code. Retain the recorded
commit and offer an explicit lookup of today's tag. Never label recorded
provenance as a verified build. Show the visibility and permanence of
a publication before the user confirms. Freeze visibility at confirmation.
On visibility_changed keep the draft, refresh repository access and require
fresh confirmation with a new key. Reuse existing Account password
confirmation, lost-issuance recovery and single disclosure for package
credentials. Clearly distinguish them from ordinary repository tokens.

On an issue or PR let members choose a saved message or the root and
attach a file from a picker or paste. Use a single paged list per
discussion, with the target clearly identified. Keep it independent
of the message composer and available on historical discussions.
Allow changing an invalid proposed filename. Show size, audience,
transfer state and success or retry beside the target. Provide progress
text for hashing, sending or receiving, and verification. Explain
that a cancelled or timed-out write might already have succeeded.
Keep drafts and uncertain attempts in memory across temporary permission
checks. Bind each attempt to its exact endpoint, fields and bytes.
Warn before leaving with unsaved work. Clear affected state on confirmed
loss of access. A failed file request must leave ordinary discussion usable.

Skip attachment requests for visitors, including signed-out readers.
This keeps public discussions open without a login redirect. Use the
last confirmed capabilities for issue and PR drafts while permission
checks pause new writes. On confirmed loss of can_push, discard
publication drafts and retries even when can_collaborate remains true.
Keep unrelated discussion drafts for a member who can still comment.
Apply the existing credential error masking to /account/package-tokens
and every child route.

Use the browser's secure context on loopback or configured HTTPS for
SHA-256. If digest verification is unavailable, disable transfers and
explain why. Fetch bytes on user action only. Verify before offering a download or
media preview. Create temporary object URLs only from verified bytes.
Revoke them on dismissal, replacement, navigation, logout or permission
loss. Abort superseded requests and discard late results. Never embed
a server content URL in an image, iframe or video. Do not autoplay.
Offer controls, an accessible filename and download fallback. Check
keyboard operation, long names and hashes, 320px and desktop layouts.

## CLI workflow

R is the repository ID. D below means R followed by issue or pull and
its number. FILE is a regular local file. ID, RELEASE and ASSET are
positive IDs. Keep --json, safe terminal text, validated origins,
authentication and exit codes. The new commands are

```text
gp attachment list D [--before ID]
gp attachment add D FILE [--target TYPE --target-id ID] [--filename NAME]
gp attachment download D ID --output PATH
gp tag list R
gp tag show R NAME
gp tag tree R NAME --oid OID [--path PATH]
gp tag blob R NAME --oid OID --path PATH
gp release list R [--before ID]
gp release show R RELEASE
gp release publish R TAG --visibility private|public --oid OID --title TITLE [--notes TEXT]
gp release assets R RELEASE [--before ID]
gp release upload R RELEASE FILE --visibility private|public [--filename NAME]
gp release download R RELEASE ASSET --output PATH
gp package list R [--before ID]
gp package show R ID
gp package resolve R NAME VERSION
gp package publish R NAME VERSION FILE --visibility private|public --kind branch|tag --ref REF --oid OID [--filename NAME]
gp package download R ID --output PATH
gp auth package-tokens [--before ID]
```

Use --anonymous for all new tag, release and package reads including
downloads. For a dedicated credential use GIT_PLATFORM_TOKEN on package
commands only. Avoid preflighting unrelated repository routes with it.
On denial with a dedicated credential, suggest checking its package
scope and repository membership. Omit the gp repo show hint because
that credential cannot read repository details.
Keep issuance and revocation in Account. Default the attachment target
to the root. Require both target options together. Default a filename
to the local basename, notes to the empty string and tree path to root.
Use --request-id for each write and print the key to stderr before
transmission. Keep --json write output equal to the server receipt.
For all three file writes accept --sha256 HEX and require it whenever
--request-id is supplied. Read the bounded bytes once, compare their
digest with the supplied lowercase hash and fail locally with exit 2
on a mismatch. Print the digest alongside the UUID on stderr before
transmission. After an ambiguous response give both flags with their
original values and instruct the user to repeat the identical command
including filename, visibility and source. Send only the verified bytes.
A caller using a package credential must supply the expected audience
explicitly like any other publisher. Never infer it by probing the repo.

Require explicit output paths. Never use a server filename as a path.
Reject stdout, existing destinations and symlinks. Fully verify the
response before making a final file visible. Use a private temporary
file in the destination directory and publish without replacement,
including when another writer wins a race. Remove partial files on
failure. JSON success prints the verified file metadata, including
target fields for attachments. For a package print only the nested file
object (ID 53 in the example), even though the download command takes
the package ID (9). Keep stdout empty on failure in JSON
mode and use the existing error envelope on stderr.
