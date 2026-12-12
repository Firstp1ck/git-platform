# Browse and manage repositories with gp

Run from the checkout root on Linux with Python 3.13. The client uses only
the standard library. In Bash, read your account or repository token without
putting it in a command argument or shell history.

```bash
read -rs -p 'Git platform token: ' GIT_PLATFORM_TOKEN
echo
export GIT_PLATFORM_TOKEN
export GIT_PLATFORM_URL=http://127.0.0.1:8000
python3.13 cli/gp.py repo list
```

The URL above is the default. `GIT_PLATFORM_URL` accepts HTTP on literal
`127.0.0.1` with an explicit port. To use a trusted HTTPS installation,
check the host before sending a token and set only the HTTPS origin.

```bash
unset GIT_PLATFORM_URL
export GIT_PLATFORM_HTTPS_ORIGIN=https://git.example.org:8443
python3.13 cli/gp.py --anonymous explore
```

Use an ASCII DNS name such as `localhost` without a trailing dot, slash,
path, query, fragment or credentials. IP addresses and all-numeric hosts
are invalid. Ports range from 1 to 65535 without leading zeroes. The
client lowercases the host and omits port 443. It verifies the certificate
and hostname, ignores proxy settings and refuses redirects. For a private
CA set `SSL_CERT_FILE` to its trusted PEM file. Git uses `GIT_SSL_CAINFO`.
Unset `GIT_PLATFORM_HTTPS_ORIGIN` to return to the loopback default.
Run `unset GIT_PLATFORM_TOKEN` when finished. Keep tokens out of clone URLs.

## Find a public repository

```bash
python3.13 cli/gp.py --anonymous explore
python3.13 cli/gp.py --anonymous explore --query 'lab/ex' --kind original
python3.13 cli/gp.py --anonymous repo resolve lab/example
python3.13 cli/gp.py --anonymous --json repo show 8
python3.13 cli/gp.py --anonymous issue list 8
python3.13 cli/gp.py explore --before 8
python3.13 cli/gp.py repo show 7
```

`repo list` shows your memberships. `explore` shows public repositories.
Use `--anonymous` before the command to ignore the token and omit
Authorization. It works only with `explore`, `repo show`, `branches`, `tree`,
`blob`, `search`, `issue list`, `issue show`, and `pr list`, `show`, `files`,
`patch`, `issues` or `threads`. It also works with `repo resolve`, `repo social`,
`profile show`, `profile repos`, `profile activity`, `project list`, `project show`
and `code-search`. Other commands reject the flag. Without it,
every command requires a token. A bad credential fails even for public reads.

Explore matches a literal part of owner/name ignoring ASCII case. Keep spaces
and punctuation inside quotes. Supply 1–129 printable ASCII characters with
at least one non-space, or omit `--query` to clear it. Choose `--kind all`
(default), `original` or `fork`. Only a readable parent counts toward the
fork filter. Use the same filters with `--before ID` to continue.

Repository rows show the ID, owner/name, visibility, effective role and
clone URL. A reader can normally comment. A read token is read-only even
for the owner. A write token follows your current permissions in one
repository and cannot manage settings. Check the four `can_*` fields in
`--json repo show ID` before scripting a change. Run the command again on
`forbidden` to see your current access.

## Publish or restrict a repository

New repositories are private. Publishing exposes every reachable branch
and its history, issues and reviews. Anyone can clone the repository.
Making it private again stops future public reads. Existing clones and
independent forks survive.

Only the owner with an account token can change visibility. Check the
target with `repo show` first. The CLI reads the current visibility and
prints the change to stderr before sending it. The exact `--confirm`
value authorizes the change without a prompt.

```bash
python3.13 cli/gp.py repo show 7
python3.13 cli/gp.py repo visibility 7 public --confirm lab/relay
python3.13 cli/gp.py repo visibility 7 private --confirm lab/relay
```

## Rename a repository or fork a public one

An owner can run `python3.13 cli/gp.py repo rename 8 relay-core` with an
account token. **The old name stays reserved permanently.** Even the owner
cannot rename back. Old Git remotes and `repo resolve OWNER/NAME` still
work under current permissions. Resolve returns the canonical name and
clone URL. The repository ID stays the same.

To make a private copy in your own account, check `can_fork` with
`repo social`. A fork copies branches and tags from a public repository
at one point in time. Issues, reviews and permissions stay with the source.

```bash
python3.13 cli/gp.py repo social 8
python3.13 cli/gp.py repo fork 8 retry-work
python3.13 cli/gp.py repo show 9
python3.13 cli/gp.py branches 9
python3.13 cli/gp.py repo social 9
```

Use the returned ID in place of 9. Human output fetches the current clone
URL, branches and, when readable, the upstream URL. If the fork has
branches but lacks `main`, the clone command selects the first branch.
When the branch list is unavailable, use `git branch -r` inside the
clone to find a branch to switch to. Run the printed `git remote add
upstream` inside the clone when you want to follow the source.
The CLI never edits your checkout. If a follow-up read fails, the fork is
still acknowledged. Refresh with the three reads above. With `--json` the
command returns just the fork receipt and skips those reads.

After a lost response, check `repo list` for a completed copy and
`repo pending-forks` or Account for reserved names. Use an account token.
A pending target is absent from ordinary repository reads. Copy the exact
retry command printed for a still-public source, including its **original**
UUID. The example below shows a separate cancellation of target 20.

```bash
python3.13 cli/gp.py repo pending-forks
python3.13 cli/gp.py repo fork 8 retry-work --request-id 2eeac73e-51db-46e2-a53a-c66e287e0849
python3.13 cli/gp.py repo cancel-fork 20 --confirm previous-work
```

HTTP 403 or 404 can leave a pending name after source access changes.
If the source disappears, only cancellation is offered. For HTTP 413
(pack over 64 MiB), cancel the reservation to release its name. After 503,
retry the same operation and UUID. Cancellation takes the pending target ID
and exact name and generates a fresh UUID. Reuse that cancellation UUID if
its response is lost. A successful cancellation retires the fork UUID.

## Stars, profiles and activity

Repository members can see your username while you star a repository.
Your biography is public wherever your profile is visible. Use an account
token for these changes and pass `--bio ''` to clear the biography.

```bash
python3.13 cli/gp.py repo star 8
python3.13 cli/gp.py starred
python3.13 cli/gp.py repo stargazers 8
python3.13 cli/gp.py profile show alex
python3.13 cli/gp.py profile repos alex
python3.13 cli/gp.py profile activity alex
python3.13 cli/gp.py profile edit --bio 'I maintain the retry library.'
python3.13 cli/gp.py activity
python3.13 cli/gp.py repo unstar 8
```

`repo social` shows the star count, your current star, the source when
readable and the server's `can_star` and `can_fork` decisions. A scoped token
can see an existing star but cannot change it. Only members can list
stargazers. Profiles count owned repositories and authored contributions
visible to you. Biographies allow up to 500 characters. Personal activity
covers memberships and readable starred repositories. Reading it leaves
Inbox untouched. Activity, starred, stargazers, profile repositories and
pending forks take the previous page's `next` ID as `--before ID`, up to
50 entries per page. Stop when `next` is null.

## Organize issues and pull requests

Readers can view projects. Writers can create up to 100 projects per
repository with unique, nonblank names of up to 80 characters. Use the
returned project ID in place of 15.

```bash
python3.13 cli/gp.py project list 8
python3.13 cli/gp.py project create 8 --name 'Client reliability'
python3.13 cli/gp.py project move 8 15 issue 1 planned
python3.13 cli/gp.py project move 8 15 pull 1 active
python3.13 cli/gp.py project show 8 15
python3.13 cli/gp.py project move 8 15 issue 1 none
```

`move` adds or moves a card to `triage`, `planned`, `active` or `done`.
Use `none` to remove it. Each board holds up to 1,000 cards. Closing an
issue leaves its position unchanged. After replaying a move, use
`project show` for the current board.

## Search across repositories

```bash
python3.13 cli/gp.py --anonymous code-search --query '^$' --mode regex
python3.13 cli/gp.py --anonymous code-search --query '^$' --mode regex --before 9
python3.13 cli/gp.py code-search --query retry_delay --mode symbol --definitions
python3.13 cli/gp.py --json code-search --query=-flag --mode literal --repo 8 --ref fix/http
```

Use one nonblank line of up to 200 characters. Git evaluates extended
regular expressions on the server. Backreferences and counted repetitions
are unsupported. Symbol mode finds whole-word text matches for ASCII names
starting with a letter or underscore and continuing with letters, digits
or underscores. Likely definitions use declaration patterns and can miss
definitions or include unrelated names. Only symbol mode accepts
`--definitions`. It filters hits in both output formats, keeping every
scanned repository and the page cursor.

Each page scans up to five readable repositories, newest IDs first.
Originals appear before recognizable forks within that page. Use the
server's `next` ID even if the last displayed repository has a different ID.
Repeat the same search with `--before ID` until `next` is null. To target
one repository use `--repo ID` without a cursor. Only that form accepts
`--ref`. The default branch is main or the first available branch in Git
order. Compare the displayed commit ID before relying on line numbers.

Empty repositories, successful scans with no matches and failed scans
are distinct. Inspect each row's `status` even on exit 0. `too_large`
means the row exceeded 200 matches, 512 KiB of raw output or 1.5 MiB of
encoded data. `unsupported` indicates unreadable text or paths.
`unavailable` includes scans that ran out of time. Repeat the search on
HTTP 503 if visibility changed while Git was running.

## Request and manage access

A signed-in visitor with an account token can request reader access to a
public repository with `python3.13 cli/gp.py access request 8`. Repeating
a pending request leaves one request for the owner.

As the owner, use an account token to review requests, grant access
directly or manage teams. Use `approve` or `deny` for a pending request.
Approval grants at least reader access. You can grant private access by
username without a request.

```bash
python3.13 cli/gp.py access list 7
python3.13 cli/gp.py access decide 7 jules approve
python3.13 cli/gp.py access set 7 alex reader
python3.13 cli/gp.py team set 7 maintainers writer
python3.13 cli/gp.py team member 7 maintainers alex add
python3.13 cli/gp.py access set 7 alex none
python3.13 cli/gp.py team member 7 maintainers alex remove
python3.13 cli/gp.py team set 7 maintainers none
python3.13 cli/gp.py access audit 7
```

The strongest current grant wins. Removing Alex's direct reader grant
leaves Alex a writer through the maintainers team. Both `set`
commands take `reader`, `writer` or `none`. Removing a team drops all its
memberships. The owner cannot be assigned or removed.

`access list` returns up to 1,000 direct grants. Pass the returned `next`
username to `access list 7 --after USER` for the next page. Every page
includes all teams and pending requests. The repository limit of 1,000
applies separately to direct grants, teams, total team memberships and
pending requests. You can still reduce larger sets of older grants.
The audit log records actual changes. An actor of `null` means an operator.

## Identify a token after a lost response

Use an account token to run `python3.13 cli/gp.py auth tokens`. This lists
active token IDs, scopes, repository numbers and issuance UUIDs. Account
tokens have no repository or issuance ID. No token secret is returned.

If the Account page lost a response while creating a token, find the exact
`issuance_id` it displayed before submission. Revoke the matching token on
Account before issuing another one. Repository and scope alone can match
several tokens. Credential changes and recovery stay on the website or
with the local operator.

`auth tokens`, `access audit` and `explore` return up to 50 items, newest
first. Use the last page's `next` ID as the exclusive `--before ID`. Stop
when `next` is null. Keep the same credentials or `--anonymous` setting.

## Browse and review

Replace `7` with the repository ID and `42` with the pull request number
returned by the server. After creating the repository, use Git to push
`main` and `fix/http` to the displayed clone URL. If the repository has no
`main`, select an existing branch with `git clone --branch BRANCH URL`.

```bash
python3.13 cli/gp.py repo create relay
python3.13 cli/gp.py branches 7
python3.13 cli/gp.py tree 7 --ref fix/http --path ''
python3.13 cli/gp.py tree 7 --ref fix/http --path src
python3.13 cli/gp.py blob 7 --ref fix/http --path src/notes.txt
python3.13 cli/gp.py pr create 7 --base main --head fix/http --title 'Update notes' --body ''
python3.13 cli/gp.py pr list 7
python3.13 cli/gp.py pr show 7 42
python3.13 cli/gp.py --json pr files 7 42
```

Use repository-relative paths. Omit `--path` on `tree` for the root.
For names beginning with a dash use `--path=-name`. Tree and blob output
includes the commit resolved for that read.

Copy the full `revision.base_oid` and `revision.head_oid` from **one**
`pr files` response into `BASE` and `HEAD` below. The patch starts at
`merge_base_oid`, but both commands take the two **branch tips**.

```bash
python3.13 cli/gp.py pr patch 7 42 --path src/notes.txt --base-oid "$BASE" --head-oid "$HEAD"
python3.13 cli/gp.py pr comment 7 42 --body 'That clarifies the change.' --base-oid "$BASE" --head-oid "$HEAD"
```

Opening a pull request requires push access.
On `revision_changed`, refresh the files and review the new patch before
submitting a new comment. On `comparison_unavailable`, `pr show` still
displays the discussion and each comment's original tips.

## Search a branch and track a fix

```bash
python3.13 cli/gp.py search 7 --ref fix/http --query 'after'
python3.13 cli/gp.py issue create 7 --title 'Clarify retry notes' --body 'Explain the fallback.'
python3.13 cli/gp.py issue create 7 --title 'Check the example'
python3.13 cli/gp.py issue comment 7 1 --body 'See the proposed change.'
python3.13 cli/gp.py issue list 7
python3.13 cli/gp.py --json issue list 7 --state open --top-level
python3.13 cli/gp.py issue show 7 1
```

Search matches a case-sensitive literal on one branch tip. Use
`--query=-flag` for a leading dash. Keep the returned commit ID with the
path and line. A later `blob` read can show a different commit. Use one
nonblank line of up to 200 characters. Narrow the query on HTTP 413
(more than 200 matches or 512 KiB of raw search output).

Users with `can_collaborate` can open issues and comment. The CLI lists
all issues by default.
Use `--state open`, `closed` or `all` and add `--top-level` to omit children.
Filters apply locally to both human output and the JSON `items` list.

Writers and owners can manage relationships and state. These examples
assume issues 1 and 2 and pull request 42 in repository 7. Issue numbers
are independent of pull request numbers.

```bash
python3.13 cli/gp.py issue link 7 2 parent 1
python3.13 cli/gp.py issue link 7 1 blocks 2
python3.13 cli/gp.py issue link 7 1 pull 42
python3.13 cli/gp.py pr issues 7 42
python3.13 cli/gp.py issue show 7 2
python3.13 cli/gp.py issue unlink 7 1 blocks 2
python3.13 cli/gp.py issue close 7 1
python3.13 cli/gp.py issue reopen 7 1
```

Here issue 2 is a child of 1, issue 1 blocks 2 and PR 42 relates to 1.
Use `unlink` with the same arguments as `link`, starting from the child
or blocker even when you found the link on the other issue. Blocking is
advisory. Closing a parent leaves its children unchanged.

## Discuss a line

Use the same path and branch tips as `pr patch`. Select the line number
in the file on the chosen side of a text hunk. The old side counts context
and deletions from the merge base. The new side counts context and additions
from the head. For the [sample patch](../docs/fixtures/change.diff), old
line 2 reads `before` and new line 2 reads `after`.

```bash
python3.13 cli/gp.py pr thread 7 42 --path notes.txt --side old --line 2 --base-oid "$BASE" --head-oid "$HEAD" --body 'Should we keep this?'
python3.13 cli/gp.py pr thread 7 42 --path notes.txt --side new --line 2 --base-oid "$BASE" --head-oid "$HEAD" --body 'After which step?'
python3.13 cli/gp.py pr threads 7 42
python3.13 cli/gp.py pr reply 7 42 5 --body 'After retry.'
python3.13 cli/gp.py pr resolve 7 42 5
python3.13 cli/gp.py pr reopen-thread 7 42 5
```

Replace 5 with the returned thread ID. With `can_collaborate`, you can
start threads, reply even after resolution or a push, and resolve or
reopen your own threads. Writers and owners can change any thread's
state. A reply leaves the state unchanged.
`pr threads` shows the stored context even when a branch is gone. Compare
both saved tips with `pr files` to check freshness. On `revision_changed`,
review the new patch and select a line again for a new submission.

## Page through notifications

```bash
python3.13 cli/gp.py --json notifications list
python3.13 cli/gp.py notifications list --state inbox --before 12
python3.13 cli/gp.py notifications done 12
python3.13 cli/gp.py notifications list --state done
python3.13 cli/gp.py notifications restore 12
```

Listing defaults to inbox and leaves each item untouched. Use the returned
`next` ID as the exclusive `--before` cursor with the same state. Each page
has up to 50 items, newest first. Stop when `next` is null. Use the
notification ID for Done and Restore. A read token cannot change inbox
state. The repository ID, issue or PR number and optional thread ID
identify the discussion.

## Recovery and automation

Every write except `repo create` prints its UUID to stderr before sending.
If the outcome is unknown, repeat the **identical** command as the same
account with `--request-id UUID` using that UUID, even after a push. You
can also supply a fresh UUID on the first attempt. Changing the target or
payload of a saved submission gives `request_id_conflict`. Omitting the
flag generates a new UUID and can create a duplicate. There are no automatic
retries. A replay acknowledges the original request, even after another
change. The server checks current permissions before replay. Refresh with
`repo show`, `access list`, `issue show`, `pr threads` or `notifications list`
to see current state. Use a new UUID for every new action. After an
uncertain `repo create`, check `repo list` before retrying the same name.

Put `--json` before the command to receive the [API response](../docs/contract.md)
on stdout. Human output escapes control characters and preserves line breaks
in previews and discussion bodies. Use JSON for exact text. Treat decoded
values as untrusted. Errors leave stdout empty. With `--json`, stderr has
one JSON object per line, including the visibility preview when applicable,
the `request_id` notice (with a `warning` for star, biography, rename
and fork submissions) and any error with `code`,
`detail` and, when available, HTTP `status`.

| Exit | Meaning |
| --- | --- |
| 0 | Success, including empty lists and non-text preview states |
| 1 | HTTP rejection or redirect |
| 2 | Invalid arguments or configuration |
| 3 | Transport failure or invalid success response |
| 130 | Interrupted during the HTTP request |

The client allows 15 seconds per socket operation and 30 seconds for the
exchange. Requests are limited to 1 MiB of JSON. Response limits are 224 MiB
for pull lists and discussions, 8 MiB for other successes and 64 KiB for
error details. Use positive decimal IDs and line numbers of 1–18 digits
without leading zeroes. The API allows 200 characters per title, 16,000
per PR description or general comment, 1,000 list entries or general
comments, 500 changed paths and 512 KiB per preview.
Binary, unsupported and oversized previews report their kind without text.
The [collaboration API](../docs/collaboration.md) allows 4,000 characters
per issue description, issue comment, thread or reply, 1,000 issues per
repository, 100 comments per issue and 100 thread messages per PR including
replies. Anchors allow 1,024 UTF-8 bytes per path and 1,000 characters per line.

The isolated HTTP and HTTPS tests use OpenSSL to generate disposable
certificates for loopback listeners. Run them with
`uv run --no-project --python 3.13 python -m unittest discover -s cli/tests`.
