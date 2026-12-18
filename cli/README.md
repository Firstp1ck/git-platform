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
CA set `SSL_CERT_FILE` to its trusted PEM file or `SSL_CERT_DIR` to an
OpenSSL hashed certificate directory. The Git commands run by gp use the
same paths. Use a single directory or PEM bundle for portability.
Support for colon-separated directories depends on Git’s TLS backend.
Standalone Git uses `GIT_SSL_CAINFO` and `GIT_SSL_CAPATH`.
Unset `GIT_PLATFORM_HTTPS_ORIGIN` to return to the loopback default.
Run `unset GIT_PLATFORM_TOKEN` when finished. Keep tokens out of clone URLs.

## Pick an account

For the short examples below, define a Bash function with absolute paths
so you can run it inside another checkout.

```bash
gp_python=$(command -v python3.13)
gp_script=$PWD/cli/gp.py
gp() { "$gp_python" "$gp_script" "$@"; }

read -rs -p 'Work token: ' GIT_PLATFORM_TOKEN_WORK
echo
export GIT_PLATFORM_TOKEN_WORK
gp account add WORK --user alice --origin https://git.example.org
gp account list
unset GIT_PLATFORM_URL GIT_PLATFORM_HTTPS_ORIGIN
gp --account WORK auth status
gp --account WORK doctor alice/relay
```

Use an account or repository token. The selector matches
`[A-Z][A-Z0-9_]{0,31}` and determines the exact variable name.
Adding an account verifies the token and username at the explicit
origin. Each authenticated invocation with a named account rechecks
the username before accessing repository data. A mismatch stops the
command. If the server lacks the identity endpoint, use the environment
settings above for commands that don't require a named account.

An explicit `--account` wins over a binding to the current worktree.
Otherwise gp uses `GIT_PLATFORM_TOKEN` and your configured origin.
If either origin variable is set alongside a named account, it must
match that account after normalization. Use an unbound checkout or
another directory for dedicated dispatch or package credentials.
`--anonymous` keeps the chosen origin and omits all credentials.

```bash
gp --account WORK repo clone alice/relay ./relay
cd relay
gp account bind WORK
gp auth status
gp doctor 7
```

`auth status` shows the selector, selection source, origin, verified
user and scope. `doctor` checks the installed Git version. With a
repository it also reports the canonical name, effective permissions,
whether the supplied name is an alias and whether the selected token
can read Git's upload-pack advertisement. It never pushes. Browser
sessions and standalone Git helpers may select different accounts.

Each linked or nested worktree has its own binding. Use
`gp account bind OTHER --replace` to change it or `gp account unbind`
to return to the environment. From outside a deleted checkout use
`gp account unbind --path /absolute/saved/root`. Listing, binding,
unbinding and removing are offline operations. Unbind every checkout
before `gp account remove WORK`, then `unset GIT_PLATFORM_TOKEN_WORK`.

gp stores only selectors, expected usernames, origins and root paths in
`~/.config/git-platform/accounts.json` (0600, at most 256 KiB). Its
directory must be 0700. You must own each location from HOME downwards.
Avoid symlinks and group or other write access on HOME and `.config`.
Concurrent edits can fail. Check `gp account list` before trying again.

## Check out, link and push an exact commit

Use a numeric repository ID or an owner/name, including a permanent
alias. The checkout directory must be new. gp stages the result beside
it and publishes it only on success. A clone checks out main when
available. Otherwise run `git branch -r` and select a branch with
`git switch BRANCH`. A PR checkout is detached at the verified head,
even when the base branch has been deleted.

```bash
gp pr checkout 7 42 ../review-42
gp browse 7
gp browse 7 --pr 42 --tab files
gp browse 7 --pr 42 --thread 9
gp browse 7 --ref fix/http --path 'notes α.txt' --line 2
gp --anonymous repo clone lab/public ../public-copy
```

`browse` prints a URL. Pull tabs are `files`, `discussion` and `merge`.
A thread selects discussion. A file link records the observed commit
even when you omit the line. Lines start at one and require a text
preview. Public browse, clone and PR checkout support `--anonymous`.
These commands never change account bindings.

From the branch you intend to publish, review `git status` and
`git rev-parse HEAD`. Supply its full 40-character lowercase commit ID.

```bash
gp repo push 7 --branch fix/http --oid "$REVIEWED_OID"
```

gp requires the current branch and commit, push permission, one ordinary
origin URL on this host and no push URL. It resolves old names and prints
the actor, canonical destination, branch and commit on stderr before
transmission. The isolated sender leaves local tracking refs and
remotes unchanged. It skips hooks, helpers, submodules and URL rewrites.
Git shortcuts have a 120-second deadline and a 1 MiB limit on each Git
output stream.

`push_rejected` means Git refused the update. `push_unverified` means
gp lost confirmation or could not verify the acknowledged update.
Compare the remote branch with the disclosed commit before trying again.
Only a verified topic with an available main gets a new pull request link.

## Script API requests

```bash
gp schema
gp api /repos --fields id,name --paginate
gp api /repos/7/issues --query limit=10 --query before=30
gp --anonymous api /repos/7/pulls --fields number,title --paginate
gp api /repos/7/issues --method POST --input issue.json --request-id "$REQUEST_ID"
```

Both commands print JSON. `schema` always reads the public catalog without
a credential. `api` checks the catalog once and uses the selected token
unless you specify `--anonymous` for a public or readable GET. Supply a
relative path under `/api/v1`, with a single leading slash. Pass distinct
query keys separately. gp encodes each value once.

Repository, issue and pull lists support comma-separated fields and
pages of 1–25 rows. `--paginate` combines strictly descending `before`
pages and returns `{"items":[...],"next":null}` only on complete success.
Use one GET per page for ranked code search and access grants. Permissions
can change between pages. On failure start again at the original cursor.
For manual paging, omit `--paginate` and pass each successful page's
`next` as `--query before=ID`. Aggregation stops at 100 pages, 8 MiB or
120 seconds. A single response can use up to 8 MiB. Narrow large pull
lists with `--fields` or `--query limit=N` and use `gp pr show` for
a large individual pull.

For `/library` and `/library/stars`, request one numbered page at a
time. For example, `gp api /library/stars --query language=python --query page=2`
returns the same page as `gp --json library stars --language python --page 2`.
Keep the filters and use each integer `next` as the next page number.
Stop at null. These routes reject `--paginate` and `--fields`. gp checks
the requested page, counts, row count and next page before printing JSON.

General writes cover issues, PR comments and threads, same-repository
pull creation, projects, profile edits, stars and notification state.
Use the dedicated commands for community settings, Discussions and fork
publication. You can read these routes with `gp api`. The `participant`
access level requires a signed-in account or a token within its scope.
For example, `gp api /community-inbox --paginate` reads your timeline.

For writes, supply a UTF-8 JSON object in a regular file or pipe it to
`--input -`. Omit `request_id` in the body.
gp inserts the canonical lowercase UUID from `--request-id`. Keep the
input and encoded request within 1 MiB. gp never automatically resubmits
a write. If the outcome is uncertain, keep the same host, account,
operation, body and UUID. On throttling, `retry_after` gives a validated
delay in seconds when available. Keep using the dedicated commands for
credentials, binary transfers, workflow control and review advice.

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
Authorization. It works only with `explore`, `repo show`, `branches`, `tree`, `overview`,
`blob`, `search`, `community show`, `discussion list`, `discussion show`,
`issue list`, `issue show`, and `pr list`, `show`, `files`,
`patch`, `issues`, `threads`, `review`, `reviews` or `checks`. It also works with
`merge list`, `merge show`, `repo resolve`, `repo social`,
`profile show`, `profile pins`, `profile repos`, `profile activity`, `project list`, `project show`,
`code-search` and all reads under `tag`, `release` and `package`, including
downloads. The account and scripting sections above describe the new
commands that support anonymous access. A bad explicit credential fails
even for public reads.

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

## Search your repositories and stars

```bash
gp --account WORK library repos --ownership mine --language python --days 30
gp library stars --q guide --ownership others --kind fork --sort changed
gp --json library stars --owner alex --min-stars 2 --page 2
gp recent --q relay
gp feed
gp --anonymous overview 10 --ref main
```

`library repos` searches your memberships, including projects you own.
`library stars` searches every readable repository you starred. A scoped
token limits both lists and `recent` to its repository. Combine these
filters on either list. The host applies them before selecting 25 rows.

| Flag | What it selects |
| --- | --- |
| `--q` | Literal part of owner/name, using the Explore rules above |
| `--owner` | Exact lowercase username |
| `--ownership` | `mine`, `others` or `all`, even if your token reduces your role |
| `--role` | Effective `owner`, `writer`, `reader`, `visitor` or `all` |
| `--visibility` | `public`, `private` or `all` |
| `--kind` | `fork`, `original` or `all`, with Explore's parent visibility rule |
| `--language` | One [filename language key](../wiki/personal-discovery.md#language-estimates) |
| `--min-stars` | Minimum star count, zero or a positive decimal of up to 18 digits |
| `--days` | Repository changed within the last 7, 30 or 90 days, regardless of when you starred it |

Repositories default to `--sort changed` and Stars to `--sort starred`
(most recent star first). Both support `changed`, `name` and `stars`
(highest count first). Start a new query on page 1. The next-page
command preserves your filters, sort and named account. Each page is
a fresh read. Use `--page` with up to nine digits and no leading zero.
Beyond the last page you still get the total match count.

Languages are estimates based on file extensions. An empty list means
the scan found no recognized files. A null estimate means coverage is
unknown. With a language filter, `unknown` counts otherwise matching
repositories that gp cannot include in the results.

`recent` shows up to 15 distinct memberships and stars by latest change.
It reports the event and UTC time when known. Search the full set with
`--q`. With an unrestricted account, `feed` suggests up to 25 unstarred
public repositories by other owners. Each suggestion shows which
languages you also use in your own public projects. Check the separate
counts for unknown source and candidate estimates even on an empty Feed.

`overview` prints the README before the root tree at the same commit.
It escapes terminal controls, leaves markup as text and explains skipped
previews. If the server lacks a requested feature, gp exits 1 and keeps
your filters intact. You can still use `tree 10 --ref main` for files,
`repo list` for memberships or `starred` for stars.

## Publish or restrict a repository

Repositories default to private. Publishing exposes every reachable branch
and its history, tags, issues, reviews, visible discussions and the history of
published fork revisions, including old proposals. Anyone can clone the repository,
read releases and download assets and packages. Discussion attachments stay
member-only. Making the repository private again stops future public reads.
Existing clones, independent forks and downloaded copies survive.

Only the owner with an account token can change visibility. Check the
target with `repo show` first. The CLI reads the current visibility and
prints the change to stderr before sending it. The exact `--confirm`
value authorizes the change without a prompt.

```bash
python3.13 cli/gp.py repo show 7
python3.13 cli/gp.py repo visibility 7 public --confirm lab/relay
python3.13 cli/gp.py repo visibility 7 private --confirm lab/relay
```

## Mirror a repository

Run `gp mirror list 1` with the owner's unrestricted account token. Check
the account, host and repository before sharing history or credentials.
Copy the repository flags and, for an operator connection, the direction,
name, URL and full revision from this listing. The examples use repository
1 and mirror 7. Replace the IDs and versions with the ones you reviewed.

Choose `push` to send history to the other server or `pull` to bring it here.
Hybrid can only push from its public store. Selecting all branches includes
published review branches before merge. Private spaces cannot be endpoints.
Even a read-only preview contacts the remote and may send a credential.

For an existing destination, use the default **Preserve** policy. Set
`REVISION` to the operator revision you reviewed. This example previews
an hourly push of two branches.

```bash
gp mirror add 1 push --repository alice/relay --mode private \
  --mode-version 1 --visibility-version 0 --remote archive \
  --url https://git.example.org/org/relay.git --revision "$REVISION" \
  --branches main,release --interval 3600 --confirm-preview
gp mirror list 1
```

If owner connections are enabled, enter a clean HTTPS URL without
`--remote` or `--revision`. For anonymous access, omit both credential
flags. Otherwise pipe a dedicated remote token to gp. Keep it out of
arguments, URLs and the platform account variables. The server operator
can read this credential. This example requests a manual pull preview.

```bash
read -rs -p 'Remote token: ' remote_token
echo
printf '%s\n' "$remote_token" | gp mirror add 1 pull --repository alice/relay \
  --mode private --mode-version 1 --visibility-version 0 \
  --url https://git.example.org/org/relay.git --username reader --token-stdin \
  --all-branches --tags --confirm-preview
unset remote_token
```

Each repository supports one pull or up to eight pushes. Choose
`--all-branches` or up to 32 exact names in `--branches`. Tags are off
unless you add `--tags`, which includes all tags, even those pointing
outside the selected branches. The default interval is 0 for manual sync.
Use 3600, 21600 or 86400 seconds for periodic checks. For push,
`--on-push` also checks for local changes at the next worker scan.

Wait for `review` in `gp mirror list 1`. Inspect both endpoints, direction,
selection, schedule and proposed changes. The list shows up to 25 changes.
The digest covers the entire plan. Anyone with destination access can read
the full history reachable from the selected tips. Pulling into a public
project publishes it. Approval also allows future automatic transfers
within this selection. Set `DIGEST` to the full digest you reviewed.

```bash
gp mirror approve 1 7 --version 3 --digest "$DIGEST" --confirm-sync
```

Preserve stops the whole update on a rewrite, deletion or independent
change. For **Exact**, first create a separate empty destination without a
README or license. Create it here for pull (private by default) or on the
remote for push. Keep the original. Add `--exact --new-destination` to
`mirror add` and use `--confirm-exact` instead of `--confirm-sync` at
approval. Exact can rewrite or delete previously synced refs. Only approve
if the pull account sees every source branch and tag or the push destination
enforces deletion protection for its current default branch.

### Check progress and recover

A receipt acknowledges the request. Check `gp mirror list 1` for the
worker's result and current version before each operation. These are
separate examples.

```bash
gp mirror sync 1 7 --version 4
gp mirror pause 1 7 --version 5
gp mirror preview 1 7 --version 6
gp mirror reconnect 1 7 --version 6 --url https://git.example.org/org/relay.git \
  --revision "$NEW_REVISION" --confirm-preview
gp mirror remove 1 7 --version 8
```

Pause stops future runs. Inspect and align conflicting refs manually,
then preview and approve again. To rotate credentials on a paused link,
reconnect to the same URL with the new operator revision or the owner
credential flags used above. Reconnect keeps the last verified state
and queues a fresh preview. To change the URL or selection, remove the
link and create a new one. Removal leaves both repositories intact.

If the worker is busy, let it finish or ask the operator to run recovery.
After a lost reply, check the list first. To replay any write, including
`mirror preview`, repeat the exact command with `--request-id UUID`,
the original reviewed flags and the same account and stdin token. A
replay can return the original receipt even after removal. With `--json`,
stdout contains only the [API response](../wiki/mirrors.md). Warnings
and request IDs go to stderr.

## Share private work in a Hybrid project

A Hybrid repository has a public Git remote and a separate private remote
for each space. A space shares its branches, uploads and PRs with one
audience. **An invitation opens all retained history**, including deleted
Git files and old review conversations. Create a separate space for a
smaller audience. Removing a member cannot recall an existing clone.

Use an unrestricted account token with the [account selector](#pick-an-account)
or a worktree binding. Anyone who can read the project can check its
mode with `gp repo mode` or `gp api`, including `--anonymous` on a public
project. Use the dedicated commands for private operations.

```bash
gp repo create garden --mode hybrid
gp repo mode 7
gp space list 7
gp space create 7 --name Release
gp space confirm 7 --plan "$PLAN" --sha256 "$DIGEST"
gp space show 7 "$SPACE"
gp space access 7 "$SPACE"
```

Replace 7 with the returned repository ID. Explicit modes are `private`,
`hybrid` and `public`. Without `--mode`, gp creates a private repository.
If Hybrid is unavailable, a request for `--mode hybrid` fails.
A new Hybrid repository blocks direct public pushes until its owner sets
the public scope. Each writer must acknowledge the current destination
and scope. The owner's scope confirmation counts as their acknowledgment.

`space create` previews an empty space. Add `--base main` to seed one
from an existing public branch. Review the actor, project, readers,
history and effects before using the plan ID and SHA-256 printed together.
Plans expire after 15 minutes. Use the same account credential to
confirm. The creation receipt contains the new space ID for `$SPACE`.

### Invite people or change a policy

```bash
gp space invite preview 7 "$SPACE" --user ben --role contributor
gp space invite confirm 7 "$SPACE" --plan "$PLAN" --sha256 "$DIGEST"
gp space invite preview 7 "$SPACE" --team release --role reviewer
gp space invite confirm 7 "$SPACE" --plan "$PLAN" --sha256 "$DIGEST"
gp space access 7 "$SPACE"
```

Use each preview's own plan and digest. A team invitation covers the
people you reviewed. Leaving the team removes that seat. Joining or
rejoining requires another invitation. The owner can delegate space
creation to a current project writer, then appoint that co-maintainer as
manager of a particular space. Authorizing automatic publication requires
a separate grant for a public target branch.

Every management action accepts a JSON object. Use a regular UTF-8 file
or pipe it to `--input -`. Keep the input and encoded request within 1 MiB.
Use distinct keys. Omit `--space` for project actions.

```bash
gp space plan 7 scope --input scope.json
printf '%s\n' '{"user":"ben","enabled":true}' | gp space plan 7 delegate --input -
gp space plan 7 publisher --space "$SPACE" --input publisher.json
gp space confirm 7 --plan "$PLAN" --sha256 "$DIGEST"
```

| Project action | Example input |
| --- | --- |
| `mode` | `{"mode":"hybrid","name":"alice/garden","seal":""}` |
| `scope` | `{"branches":["main"],"paths":["README.md","docs/"]}` |
| `acknowledge` | `{}` |
| `delegate` | `{"user":"ben","enabled":true}` |
| `create` | `{"name":"Release","base":"main"}` |

| Action with `--space "$SPACE"` | Example input |
| --- | --- |
| `invite` | `{"user":"ben","team":"","role":"manager"}` |
| `remove` | `{"user":"ben"}` |
| `publisher` | `{"user":"ben","base":"main","enabled":true}` |
| `consent` | `{"token_id":"7"}` |
| `copy` | `{"file_id":"1","destination":"dddddddddddddddddddddddddddddddd"}` |
| `restore` | `{}` |
| `rule` | `{"branch":"candidate","base":"main","paths":["README.md"],"pushers":["ben"],"additions":false,"deletions":false}` |
| `pause` | `{"rule_id":"1"}` |

Use `mode` to enter or leave Hybrid. **Switching from Private exposes the
ordinary project and its history publicly.** Check the exact owner/name.
On exit set `seal` to the sorted, comma-separated active space IDs.
Re-entering Hybrid leaves those spaces sealed. Restoring one grants
access to the owner alone. A copy shares only the named upload in a
different space of the same project. Check both audiences and the digest.

### Clone, preview and push

Use the link from `gp space access` to issue a dedicated read or write
Git token in the browser. Check the account, space and publishing rules.
The secret appears once. If lost, revoke it and issue another. Keep the
ordinary API token selected. gp reads the Git token only from the
environment and never saves it.

```bash
read -rs -p 'Space Git token: ' GIT_PLATFORM_SPACE_TOKEN
echo
export GIT_PLATFORM_SPACE_TOKEN
gp space clone 7 "$SPACE" ./release
cd release
gp space branches 7 "$SPACE"
gp space tree 7 "$SPACE" --ref main
gp space blob 7 "$SPACE" --ref main --path README.md
git switch -c candidate
gp space push 7 "$SPACE" --branch candidate
```

This example starts with a space seeded from public `main`. Use a new
directory. If the space is empty, commit a file before pushing. gp
checks the exact private origin, selected account and current branch.
It pushes the committed branch and verifies the remote tip. Use a separate
checkout for each space. A different origin or push URL stops the push.

Plain Git works independently with a path-aware credential helper.
Copy the private URL from `space show` and verify its origin and exact
`/git/spaces/7/SPACE.git` path. Use your account username and dedicated
Git token when Git asks. Never embed the token in the URL.

```bash
git clone -c credential.useHttpPath=true "$PRIVATE_URL" ./another-checkout
cd another-checkout
git switch candidate
git push -u origin candidate
```

### Publish selected files automatically

First push the private branch with the selected files identical to the
public base, including modes. The owner or a delegated publisher can
then review and activate a rule. Repeat `--path` and `--pusher` as needed.
Match literal files or directory prefixes ending in `/`. Additions and
deletions each need explicit permission via `--additions` or `--deletions`.

```bash
gp space rule preview 7 "$SPACE" --branch candidate --base main \
  --path README.md --pusher ben
gp space rule confirm 7 "$SPACE" --plan "$PLAN" --sha256 "$DIGEST"
```

After an audience or policy change, each writer reviews the new terms
for their own write token. Use the numeric token ID from `access`.
Confirming consent updates the existing token in place.

```bash
gp space access 7 "$SPACE"
gp space consent 7 "$SPACE" --token-id 7
gp space confirm 7 --plan "$PLAN" --sha256 "$DIGEST"
```

As Ben, commit the public README edit and private notes in your private
checkout. **The whole selected file can become public on the next push,
without another prompt.** The optional preview reads the current audience,
rule and remote tip, then compares committed files locally. It lists the
other changed paths without their contents. Fetch first if the remote
tip is missing locally. The preview refuses incomplete output, including
selected binary files or more than 1 MiB of selected text.

```bash
gp space preview 7 "$SPACE" --branch candidate
gp space push 7 "$SPACE" --branch candidate
gp space status 7 "$SPACE" --branch candidate
unset GIT_PLATFORM_SPACE_TOKEN
```

Ordinary `git push` uses the same gateway. A successful private push can
leave publication pending or held. The gateway creates a separate public
commit and PR for eligible edits. Public visibility can start before merge.
Check `status` for the outcome. The branch filter selects from the latest
50 updates across the space. For an uncertain push, compare `git rev-parse
HEAD` with `space branches` and check `status` before retrying. Treat
`authorized`, `installed` and recovery states as possible disclosure.
Managers can inspect the latest 50 audit events with
`gp space audit 7 "$SPACE"`. A held rule needs a fresh matching baseline
and confirmation. To pause a rule, review and confirm the pause plan.
To retire your own token, use its numeric ID and the current space version.

```bash
gp space rule pause 7 "$SPACE" 1
gp space confirm 7 --plan "$PLAN" --sha256 "$DIGEST"
gp space revoke 7 "$SPACE" 7 --version "$VERSION"
```

### Share an upload or review a private branch

Use the current version from `space show`. Upload regular files up to
16 MiB. Downloads verify size and SHA-256 before publishing a new file.
Withdrawal leaves metadata and previously downloaded copies intact.

```bash
gp space upload 7 "$SPACE" build.bin --version "$VERSION"
gp space files 7 "$SPACE"
gp space download 7 "$SPACE" 1 --output ./received.bin
gp space withdraw 7 "$SPACE" 1 --version "$VERSION"
```

For a new private PR, take both full commit IDs from `space branches`.
Reviewers use the generation and tips from `space pr show`. A private
merge never publishes. A destination with an active rule blocks merging.

```bash
gp space pr create 7 "$SPACE" --version "$VERSION" --base main --head candidate \
  --base-oid "$BASE_OID" --head-oid "$HEAD_OID" --title 'Update the guide'
gp space pr list 7 "$SPACE"
gp space pr show 7 "$SPACE" 1
gp space pr comment 7 "$SPACE" 1 --version "$VERSION" --generation "$GENERATION" \
  --base-oid "$BASE_OID" --head-oid "$HEAD_OID" --body 'Please check the heading.'
```

Replace `comment` with `approve`, `request-changes`, `close`, `reopen` or
`merge`. Comments and change requests require a message. Omit `--body`
for close, reopen and merge. Review changes to the audience, policy,
generation or tips before making a fresh decision with a new UUID.

## Rename a repository or fork a public one

An owner can run `python3.13 cli/gp.py repo rename 8 relay-core` with an
account token. **The old name stays reserved permanently.** Even the owner
cannot rename back. Old Git remotes and `repo resolve OWNER/NAME` still
work under current permissions. Resolve returns the canonical name and
clone URL. The repository ID stays the same.

To make a private copy in your own account, check `can_fork` with
`repo social`. A fork copies branches and tags from a public repository
at one point in time. Issues, reviews, attachments, releases, packages and
permissions stay with the source.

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

## Invite participation and discuss a question

Outside participation starts disabled. An owner with an unrestricted
account token can enable it with the current settings `version`. This lets
signed-in visitors with unrestricted accounts post discussions and propose
changes from their own direct forks while the repository is public.
Turning it off stops those posts, proposals and updates. Existing history
stays available to readers. Members with collaboration rights can still
post, including in private repositories with a scoped write token.
Check `can_post` and `can_propose` in `community show`.

```bash
gp community show 7
gp community set 7 --outside true --version 0
gp --anonymous discussion list 7 --category qna --state open --q 'run the tests'
gp community show 7
gp discussion create 7 --category qna --title 'How do I run the tests?' \
  --body 'Is there a quick local check?' --visibility-version 1
gp discussion show 7 3
gp discussion reply 7 3 --body 'Run scripts/check.sh.' --visibility-version 1
gp community inbox
```

Check the audience before each post and copy its `visibility_version`
from `community show`. Use a nonblank title up to 200 characters and
a nonblank body up to 4,000. Categories are `general`, `ideas` and `qna`.
Search matches a literal title substring of 1–100 characters, ignoring
ASCII case. Keep your filters and pass `--before N` with the returned
`next` for older topics or timeline entries. Both lists return up to 25.
The timeline links to discussions and fork PRs you can still read and
has no unread state. It is separate from `notifications list`.

For each control below use the current discussion `version` from
`discussion show`. Replace the example IDs and versions with yours.
A topic author with posting rights or a writer can select or replace
the accepted answer on open Q&A. The link points to the original reply.
Writers and owners can close a topic to replies, reopen it or moderate
individual replies and whole topics. Omit `--reply` to hide or restore
the topic. Hiding a topic or its answer clears the selection permanently.
Restoring a topic leaves individually hidden replies hidden.

```bash
gp discussion answer 7 3 9 --version 1
gp discussion unanswer 7 3 --version 2
gp discussion close 7 3 --version 3
gp discussion hide 7 3 --reply 9 --version 4
gp discussion restore 7 3 --reply 9 --version 5
gp discussion reopen 7 3 --version 6
```

On `community_changed`, `discussion_changed` or `visibility_changed`,
read the setting, topic or audience again before making a new decision.
If the server lacks the community endpoints, these commands return
`not_found`. PR review and notifications still work independently.

## Propose a commit from your fork

Use an unrestricted account. Select the public upstream by ID and a
direct fork listed under your account. Here upstream 7 and private fork
12 both use `main`. Push your change to the fork before previewing it.

```bash
gp community show 7
gp pr sources 7
gp pr preview-fork 7 --source 12 --base main --head main
```

**Review the full history before confirming.** The author, fork branch
name, commit, metadata and all reachable history can become public,
including deleted files and merged ancestors outside the changed-file
list. These revisions can remain available after closure, squash, updates
and later private pushes. The fork itself can stay private.

Human preview prints the publication command. Replace TITLE and BODY,
or use the following example with the upstream name, both full lowercase SHA-1 IDs and both
visibility versions from that one preview. Use `--body ''` for no description.

```bash
gp pr create-fork 7 --title 'Document checks' --body 'Add a local command.' \
  --upstream-name "$UPSTREAM_NAME" --source 12 --base main --head main --base-oid "$BASE" --head-oid "$HEAD" \
  --visibility-version "$UPSTREAM_VERSION" --source-visibility-version "$FORK_VERSION" \
  --confirm-publish-history
gp pr show 7 42
gp pr checkout 7 42 ../proposal-42
```

A push alone never updates the PR. The original author can preview a
different head on the same fork and branch pair. Replace the upstream name and all four values
from the new preview and use its current `generation` for `G`.

```bash
gp pr preview-fork 7 --number 42 --source 12 --base main --head main
gp pr update-fork 7 42 --generation "$G" --source 12 --base main --head main \
  --upstream-name "$UPSTREAM_NAME" --base-oid "$BASE" --head-oid "$HEAD" --visibility-version "$UPSTREAM_VERSION" \
  --source-visibility-version "$FORK_VERSION" --confirm-publish-history
```

Both writes print the disclosure, pins and request UUID on stderr before
submission. After success gp checks the current PR. With `--json`, stdout
keeps the original receipt even when the import is pending, another
revision is current or the refresh fails. Read `pr show` again before
checking out. If the outcome is unknown, repeat the identical command
with the original account, flags and `--request-id UUID`. After a definite
`revision_changed` or `visibility_changed`, preview again and review the
new values before confirming a new submission.

`author:branch` is a label. Checkout fetches the published proposal ref
from the upstream alone. Reopening can advance the generation while the
ref stays unchanged. gp verifies the commit, current ref, generation,
readiness and upstream URL before publishing a detached checkout.
A missing ref, missing metadata or pending import leaves no checkout.

While outside participation is enabled, a nonmember author with
`fork.can_comment` can use `pr comment`, `pr thread`, `pr reply` and
resolve or reopen their own threads on this public PR. This grants no
general member permissions. Updates invalidate prior votes, checks and
queued merges. Fork PRs cannot run workflows, so required runner checks
can block a merge. Review the [shared contract](../wiki/community.md)
for limits and recovery details.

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

### Choose public pins

**Anyone may see your pins, profile and current and future biography
once you publish a pin.** Check the biography and repository IDs first.
Use an unrestricted account token to edit pins. Public repositories you
own and other people's public repositories you star are eligible,
including forks. A private project cannot appear in this list.

```bash
gp library repos --ownership mine --visibility public
gp library stars --ownership others --visibility public
gp pins show
gp pins set --version 0 --ids 8,10 --confirm-public
gp --anonymous profile pins lab
gp pins set --version 1 --clear
```

Use the version from `pins show` for each replacement. Supply the full
order as 1–12 distinct IDs with no spaces or use `--clear`. Confirm with
`--confirm-public` when going from no pins to one or more. Omit it when
clearing. Making a project private or unstarring someone else's project
removes the pin. Publishing or starring it again leaves it unpinned.

gp prints the request UUID and any confirmation warning to stderr before
sending. If the acknowledgement is lost, retry the identical command
with `--request-id UUID`, including the same version, order and confirmation.
A replay returns the original receipt. Human output separately refreshes
the current list. A failed refresh leaves the save acknowledged. With
`--json`, stdout contains only `{"ok":true}` on success. On a conflict,
use `gp pins show` to compare the saved order before deciding on a new
edit. Only `pins set` can submit the replacement through gp.

`profile pins USER` shows only the pins visible to you. A 404 can mean
the person is missing or hidden, or the host lacks pins. Check
`gp profile show USER` with the same credentials.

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
`project show` for the current board. A PR card can be open, closed or
merged in any column. If the server rejects `lifecycle=1` with
`400 invalid_input`, gp reads the board once without that option.
That response labels every PR open, so gp displays `unknown` for those cards.
JSON preserves the server's original values.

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

`auth tokens`, `auth package-tokens`, `auth dispatch-tokens`, `access audit`
and `explore` return up to 50 items, newest first. Use the previous page's
`next` ID as the exclusive `--before ID`. Stop when `next` is null. Keep
the same credentials or `--anonymous` setting.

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

Opening a same-repository pull request requires push access and two different branches.
On `revision_changed`, refresh the files and review the new patch before
submitting a new comment. On `comparison_unavailable`, `pr show` still
displays the discussion and each comment's original tips.

## Review a specific comparison

`pr list` and `pr show` display the recorded state, or `unknown` if the
server omits it. A replay of `pr create` still describes the PR at creation.
Use `pr review` for current blockers, permissions, effective votes and checks.
The [review API](../wiki/landing.md) can show earlier merge evidence even
when a missing branch prevents a new comparison.

```bash
python3.13 cli/gp.py --json pr review 7 42
python3.13 cli/gp.py pr reviews 7 42
python3.13 cli/gp.py pr checks 7 42
```

The two histories include superseded entries. Compare their generation and
both tips with the summary. Histories and `merge list` return up to 50 rows,
newest first. Pass `--before ID` with the returned `next` value to continue.

Read the patch for the exact tips in `pr review`. Set `G`, `BASE` and `HEAD`
from that same summary's `generation`, `revision.base_oid` and
`revision.head_oid`. Use full lowercase SHA-1 IDs. Stop if `revision` is null.
The following decisions are alternatives for a writer other than the author
with `can_decide`. A read token cannot vote.

```bash
pin=(--generation "$G" --base-oid "$BASE" --head-oid "$HEAD")
python3.13 cli/gp.py pr decide 7 42 approve "${pin[@]}"
python3.13 cli/gp.py pr decide 7 42 request_changes "${pin[@]}" --body 'Cover the retry limit.'
python3.13 cli/gp.py pr decide 7 42 withdraw "${pin[@]}"
```

Only your latest eligible decision counts. A change request needs a nonblank
body and blocks merging even without branch protection. Other decisions can
omit `--body`. The limit is 4,000 characters. Voting leaves discussion threads
unchanged.

Only the owner using an account token can report a manual check
(`can_report`). Choose `pending`, `success`, `failure` or `cancelled`.
The latest report for each required manual check must be `success`.
The `checks_required` blocker also covers missing or unsuccessful runner
checks. Members can compare `pr runner-checks` with the generation and
revision in `pr review`. Refresh both if they differ.

```bash
python3.13 cli/gp.py pr check 7 42 tests success "${pin[@]}"
```

## Ask for advice on a pull request

Run gp from a trusted installation outside the checkout under review.
Members can read shared advice. Only a collaborator can prepare a review
or share text. Advice never changes a vote, check or merge requirement.

```bash
python3.13 cli/gp.py advice policy 7
python3.13 cli/gp.py advice list 7 42
```

The operator lists available routes. The owner enables a subset with an
unrestricted account token. Only routes on both lists work. For example,
at policy version 0 the owner could enable two routes with
`python3.13 cli/gp.py advice set-policy 7 --version 0 --routes openai-api,openai-codex`.
Use the current version and `--routes ''` to disable all routes. Existing
advice remains readable in pages of 25. Use `--before ID` to continue.
Compare the generation and both tips with the current open PR before
relying on an entry. Reopening a PR changes its generation.

### Check what will leave your machine

Copy the preview command from **Review and merge** or use the `pin` array
above with the current policy version, route and model. Keep the same
trusted Git host configured throughout. The follow-up commands printed
by preview set the same origin for each invocation and use the absolute
paths of the interpreter and script that ran the preview. A preview with
a named account pins `--account NAME` in both printed commands, including
when the current checkout supplied the binding. Keep the matching
`GIT_PLATFORM_TOKEN_NAME` available when switching directories.

```bash
review=(7 42 "${pin[@]}" --version "$VERSION" --route "$ROUTE" --model "$MODEL")
python3.13 cli/gp.py advice preview "${review[@]}"
```

Check the origin, account, audience, destination, instructions and patches.
The host examines up to 20 paths and selects up to 64 KiB of patch data.
Omitted paths stay out of the prompt. With no selected patches, stop here.
If you can send this code, set `CONFIRM` to the displayed SHA-256. A run
checks a fresh preview against that digest. If anything changes, inspect a
new preview. Choose the command for the route you previewed.

### Send one API request

Supply only the selected key in the local command's environment. Keep
keys out of arguments, shell history and the Git host.

| Route | Destination | Key |
| --- | --- | --- |
| `openai-api` | api.openai.com | `OPENAI_API_KEY` |
| `google-api` | generativelanguage.googleapis.com | `GEMINI_API_KEY` |
| `anthropic-api` | api.anthropic.com | `ANTHROPIC_API_KEY` |

Check the provider's data terms. Google may use unpaid requests to
improve its products depending on your tier and region. Each run may
cost money, even if the provider times out or hits the 8,192-token limit.
The request has a 300-second deadline and a 1 MiB response limit.

```bash
private=$(mktemp -d)
python3.13 cli/gp.py advice run "${review[@]}" --confirm "$CONFIRM" --output "$private/answer"
```

gp reserves a new mode 0600 file before sending. You must own its parent
directory and only you may have write access. Avoid symlinks anywhere in
the path. gp saves the complete answer before printing it. If stdout
fails, check the file. A failed run can leave an empty or partial file.
gp refuses to reuse it and never retries a provider request. Check your
usage before choosing another path.

### Export a prompt for a signed-in tool

```bash
private=$(mktemp -d)
python3.13 cli/gp.py advice run "${review[@]}" --confirm "$CONFIRM" --handoff > "$private/prompt"
```

Redirection captures the exact prompt. A terminal shows escaped text.
gp leaves the session, account, billing and model selection to you.
Use an empty workspace outside the checkout. Start without Git credentials,
provider overrides, `OPENAI_API_KEY`, `CODEX_API_KEY`, `GEMINI_API_KEY`,
`GOOGLE_API_KEY`, `ANTHROPIC_API_KEY` or `ANTHROPIC_AUTH_TOKEN`. Disable
tools, extensions and unrelated context. Stop if you cannot isolate the
session. Check your model and billing, then paste the prompt as review data.

- For `openai-codex`, verify ChatGPT sign-in in Codex.
- For `google-antigravity`, check the Google account and plan in Antigravity.
- For `anthropic-claude-code`, check subscription sign-in with `/status` in Claude Code.
  An approved API key can change billing.

### Share only the text you reviewed

Save or edit the answer in a regular UTF-8 file. Use the origin, actor
and visibility version from the preview. Members will see the text under
your name with your declared route and model.

```bash
python3.13 cli/gp.py advice share "${review[@]}" --origin "$ORIGIN" --actor "$ACTOR" \
  --visibility-version "$VISIBILITY_VERSION" --body-file "$private/reviewed.txt"
```

Use `--body-file -` for piped input. The limit is 16,000 characters,
64,000 bytes and 30 seconds. gp preserves final newlines and prints
the body SHA-256 and request UUID before sending. To recover a lost
acknowledgment, repeat the same **share** with `--request-id UUID` and
`--sha256 BODY_DIGEST`. Keep the original bytes, account and origin.
On `actor_changed`, restore the original account token. Sharing and
replaying a share never contact the provider.

With `--json`, preview returns `origin`, `preview` and `sha256`. Run
returns `route`, `model`, `sha256`, `kind` (`answer` or `handoff`) and
`text`. Both digests confirm the preview. The share digest covers only
the reviewed text. Keep stdout private and treat the content as untrusted.

## Submit and verify a merge

Writers with `can_manage` can merge, queue, cancel waiting work, close or
reopen. Choose one submission. A merge commit has the base and head as
parents, in that order. A squash has only the base as its parent. Either
method accepts `--queue`. The blockers `queue_only` and `queue_waiting`
prevent direct submission.

```bash
python3.13 cli/gp.py pr merge 7 42 "${pin[@]}" --method merge
python3.13 cli/gp.py --json pr merge 7 42 "${pin[@]}" --method squash --queue
```

An operator must run the queue. The original token and permissions must
still be valid at dispatch. On a conflict, refresh `pr review` and inspect
any new comparison before making a new submission. Never change the pins
on a retry.

**Exit 0 on submission means the server accepted an attempt.** Even a direct
attempt can end in conflict or fail. Human output prints the attempt ID
and reads its status once. JSON returns only the receipt. Use its `id` in
place of 23 below. If the lookup fails, repeat `merge show` for that ID.
Do not submit another merge.

```bash
python3.13 cli/gp.py merge list 7
python3.13 cli/gp.py --json merge show 7 23
```

The list shows recorded status. To confirm landing, require `status` equal
to `merged` and `result.verified` equal to true on the individual attempt.
Check the commit, tree and ordered parents. `result.reachable` reports
whether the current target still contains that commit in its history.
A later commit may have reverted the change. A null value means reachability
is unknown, for example after target deletion or failed verification.

To stop a waiting attempt, use `merge cancel`. Closing also cancels waiting
work. Reopening increments the generation and requires fresh reviews.
Use the current generation for each action. Merged PRs are final.

```bash
python3.13 cli/gp.py merge cancel 7 23
python3.13 cli/gp.py pr close 7 42 --generation "$G"
python3.13 cli/gp.py pr reopen 7 42 --generation "$G"
```

On a structured `503 recovery_required`, the server refused the new write.
Contact the operator with the repository ID and any known attempt ID.
For `503 service_unavailable`, a lost response or a malformed reply to a
write, follow [the retry instructions](#recovery-and-automation) with
the original UUID and identical fields.

## Protect an exact branch

All policy commands require the owner's account token. Protection blocks
direct pushes and deletion even by the owner. `policy list` includes rules
for branches that have disappeared. You can still inspect and remove them.

```bash
python3.13 cli/gp.py policy list 7
python3.13 cli/gp.py policy show 7 --branch main
python3.13 cli/gp.py policy set 7 --branch main --version 0 --approvals 1 --checks tests,build --queue-only
python3.13 cli/gp.py policy remove 7 --branch retired --version 1
```

Use the version from `policy show` for each edit. It starts at zero and
survives removal. On `policy_changed`, read the rule again before editing.
Human output refreshes it once after acknowledgement. With `--json`, run
`policy show` separately since a replay can acknowledge an older edit.

`policy set` replaces the manual settings and keeps any required workflows.
Supply 0 to 10 approvals and up to 16 unique manual check names matching
`[a-z0-9][a-z0-9_-]{0,31}`, separated by commas without spaces.
Omitting `--checks` clears the list. Omitting
`--queue-only` allows direct merges. You can protect up to 32 branches with
names of at most 255 UTF-8 bytes.

## Inspect YAML Actions workflows

Use `gp actions` for [GitHub Actions workflows](../wiki/actions.md) in
`.github/workflows/`. The commands below only read the server. The public
manifest shows whether execution is enabled and which features and action
versions the installation supports. Use `--json` for the full conditions
and evidence.

```bash
gp --anonymous actions manifest
gp --anonymous --json actions manifest
gp actions workflow list 7
gp actions workflow show 7 12
gp actions workflow history 7 12
gp actions workflow requirements 7 --branch main
```

Repository members can list the latest policy for each workflow path.
Replace `7` with the repository ID and `12` with a policy ID from the
list. Each approval or disablement creates a new policy ID. `show`
displays that exact revision, including its source commit, approval
fingerprint and dependency pins. An enabled policy still needs an eligible
runner pool and execution enabled on the installation.

`history` lists revisions of the same path, newest first. Use the
printed `--before` command for the next page. Repository administrators
can use `requirements` to check the branch rule version, required jobs
and whether those jobs must also pass in the merge queue.

## Change required Actions jobs

As a repository administrator, read the current rule before editing it.
The version belongs to the branch rule and is shared with merge settings.
The following example assumes the command returns version 3 for `main`.

```bash
gp actions workflow requirements 7 --branch main
gp actions workflow require 7 --branch main --version 3 \
  --job .github/workflows/ci.yml:build \
  --job .github/workflows/ci.yml:lint --queue false
```

**This replaces the entire list.** Include every job you want to keep,
up to 16 distinct entries. Use the job ID from the YAML, such as
`build` or `call/build` for a called workflow. Each path needs an
enabled policy that runs on `pull_request`, and the branch must be
protected.

Choose `--queue true` to require these jobs again on the merge candidate.
That requires a queue-only branch rule, a repository outside Hybrid mode
and a `merge_group` trigger on each workflow. Choose `--queue false`
to require the jobs only on the pull request.

To remove all required Actions jobs and their queue checks, use
`--clear` alone in place of the jobs and queue choice. For example,
if the current rule is at version 4, run
`gp actions workflow require 7 --branch main --version 4 --clear`.

A change advances the version by one. Repeating the same selection at
the current version leaves it unchanged. If the server rejects a stale
version, read the rule again and review the intervening changes. If the
response was lost, repeat the original command with the same account,
server and `--request-id UUID` printed before the write. The receipt can
describe an older rule. Use `requirements` to check the current one.

## Review and approve a YAML Actions workflow

Use the repository owner's unrestricted account token. Start with a
preview of the branch, full ref or commit you want to review.

```bash
gp actions workflow validate 7 .github/workflows/ci.yml --ref main
```

Validation saves nothing. A successful request can report `valid`,
`invalid` or `unsupported`. In scripts, use `gp --json` and check
`status` before proceeding. The report includes diagnostics, permissions,
runner pools and changes to workflow files and dependency pins.

If no local pool matches a job, check the `runner-label` diagnostic and
the job's `runs-on` selection. The terminal shows up to 128 labels per
list and shortens labels longer than 256 characters. Quotes make leading
and trailing whitespace visible. Use `gp --json actions workflow validate`
with the same arguments for the complete report, including repeated labels
in their original order.

For a valid workflow, review the suggested approval command. It uses the
full commit from `source_commit`, so a branch update cannot change which
commit you approve. Use `--version 0` for the first approval. For later
approvals, use `current_policy.version` from the preview.

```bash
# Set COMMIT to the full 40-character commit you reviewed.
gp actions workflow approve 7 .github/workflows/ci.yml --oid "$COMMIT" --version 0
```

The server resolves the pins again. Compare the returned fingerprint
and pins with the preview. If someone changed the policy in the meantime,
validate again and review the new version. Approval does not start a run.

To disable the workflow, use its current policy ID from `list`.
For example, if the ID is 12, run `gp actions workflow disable 7 12`.
This creates a disabled revision and invalidates pending and waiting
admissions for that workflow.

If the response to either write is lost, repeat the same command with
the same account and server, adding `--request-id UUID` with the ID
printed before the write. The server returns the original receipt even
if the policy has changed since then. Use `list` to check its current state.

## Dispatch an approved YAML Actions workflow

You need push access, a current enabled policy with a `workflow_dispatch`
trigger and a commit that matches the approval. Use `gp actions workflow
list 7` to find the policy ID. The installation must have execution
enabled and an eligible runner pool. Native workflow dispatch tokens
cannot start YAML Actions runs.

For repository 7 and policy 20, set `COMMIT` to the full lowercase
40-character commit ID. If the workflow takes inputs, save them as a
UTF-8 JSON object in `inputs.json`. Use the names declared by the workflow.

```json
{"greeting": "hello", "verbose": false, "ratio": 0.5}
```

```bash
gp actions workflow dispatch 7 20 --oid "$COMMIT" --inputs-file inputs.json
```

Omit `--inputs-file` to send an empty object and use workflow defaults.
The file and the encoded request must each fit within 1 MiB. Use strings,
booleans or finite numbers. Write integer literals in the range
−9,007,199,254,740,991 to 9,007,199,254,740,991. Keep secrets out of
inputs. The terminal summary lists input names, but run data and
`--json` include the values.

The receipt records the run ID and status when the server accepted the
request. Jobs can appear later. If the response is lost, **reuse the
request ID** printed on standard error before the write. A new ID can
start a second run. Keep the same server, account, policy, commit and
file bytes. Use the original SHA-256 printed alongside the request ID.

```bash
gp actions workflow dispatch 7 20 --oid "$COMMIT" --inputs-file inputs.json \
  --request-id "$REQUEST_ID" --sha256 "$SHA256"
```

For a request without a file, repeat the original command with just
`--request-id "$REQUEST_ID"` added. The CLI never retries automatically.

## Inspect YAML Actions runs

Repository members can check the current state of a run after dispatch.
These examples use repository 7 and run ID 51.

```bash
gp actions run list 7
gp actions run show 7 51
gp actions run jobs 7 51
gp --json actions run show 7 51
```

`list` returns up to 50 runs, newest first. Use the **run ID** in the
first column for `show` and `jobs`. The number with a `#` is the run's
sequence number in that repository. For older runs, follow the next-page
command or pass the previous page's `next` value to `--before`.

`show` gives the event, commit, latest attempt, policy, waiting jobs and
attempt history. A rerun keeps the run ID. Its latest attempt can have a
different requester. If admission failed before any jobs were created,
check the reason and diagnostics here.

`jobs` shows each job in the latest attempt, including its numeric row ID,
workflow key, matrix cell, step results and log availability. A reused job
points back to the earlier row that produced its results. A step can fail
and still have a successful conclusion if its workflow allows the failure.

The terminal summaries omit input and step output values. With `--json`,
`show` and `jobs` both return the full run document, including those values.
The JSON list contains the full documents for the page. Check the contents
before sharing them.

## Read and search YAML Actions logs

```bash
gp actions run logs 7 51
gp actions run logs 7 51 --job 103 --find 'test failed' --context 4
gp --json actions run logs 7 51 --job 103
```

Without `--job`, the server picks the first job of the latest attempt.
To choose another, use the numeric row ID from `gp actions run jobs 7 51`.
For a reused job, select its row in the latest attempt to read the original
output. If that row is missing, the command stops.

Each line shows its number, step phase and step ordinal. Search matches
literal text (1–200 characters) with the same case, before the CLI escapes
control characters for display. A `>` marks a matching line. You get two
lines of context on each side by default, adjustable from 0 to 10. Context
stays within each log chunk. Overlapping ranges appear once.

The terminal shows up to 2,000 log lines, 200 matching lines and 1,000
characters per line. Use `--json` without search options for the full
published log. If the runner pool's byte limit cut the log short, the
missing text is unavailable in either format.

The server returns 409 if the attempt has no job yet or cleanup and final
checks haven't released the log. A published log can be empty. After the
log expires (410), you can still inspect job and step results.

## Cancel or rerun a YAML Actions run

Writers can request cancellation of the latest attempt. Use the numeric
run ID from `gp actions run list`.

```bash
gp actions run cancel 7 51
gp actions run show 7 51
```

Check progress after cancelling. Launched jobs still need to stop and
clean up. Jobs with `always()` or `cancelled()` conditions can still start.

Once the attempt finishes, choose one of these rerun commands.

```bash
gp actions run rerun 7 51
gp actions run rerun 7 51 --failed
gp actions run rerun 7 51 --job build --job call/test
```

The first command reruns the whole workflow. `--failed` selects failed and
cancelled jobs. For a specific selection, pass workflow job or call keys
to `--job`. Look up the job key in `gp actions run jobs 7 51`. The numeric
row ID in that output is for reading logs.

Both partial modes rerun all cells of each selected job and its dependents.
Other jobs can reuse their earlier results. If a required artifact has
expired, the server can require a full rerun. You decide whether to run it.

The CLI prints a request ID to stderr before each write. If the reply is
lost, repeat the same command with `--request-id "$REQUEST_ID"`, keeping
the original ID, account and order of all `--job` options. A new ID can
cancel a newer attempt or start another rerun.

Replaying a request returns its saved receipt. A rerun receipt shows
reused jobs before the scheduler adds fresh ones. Use `show` or `jobs`
for current progress. With `--json`, stdout contains the complete receipt,
including input and step output values.

## Download a YAML Actions artifact

List the outputs for a run and choose the artifact ID from the attempt
and job you want. Here, 7 is the repository ID, 51 is the run ID and 82
is the artifact ID.

```bash
gp actions artifact list 7 51
gp actions artifact download 7 51 82 --output ./build.bin
```

Two attempts can use the same filename. The command requests only the
selected ID. The server checks whether the latest passing attempt produced
or reused that output. A name unsuitable for a release can still be
downloaded. Expired artifacts and failed-job diagnostics are unavailable.

Choose a new file in an existing directory. The CLI checks the length and
SHA-256 against the listing and response headers before saving the original
bytes to a private file. It leaves existing paths alone. Archives stay packed.
With `--json`, stdout contains the list or the saved artifact’s metadata.
The bytes always go to the file you choose.

## Promote a YAML Actions artifact to a release

As a writer, use your account token. Check that the release points to
the commit the run tested. Review the repository’s visibility, then find
the exact artifact ID, filename and SHA-256 in the list. For example,
repository 7 has a run with ID 51 and a release with ID 17.

```bash
gp repo show 7
gp actions run show 7 51
gp release show 7 17
gp actions artifact list 7 51
```

For artifact 81 named `dist`, set `SHA256` to the reviewed lowercase digest.
Only run the following command when you want to publish a separate copy.

```bash
gp actions artifact promote 7 51 81 --release 17 --filename dist \
  --sha256 "$SHA256" --visibility private
```

The asset keeps its filename. Anyone can download it if the repository
is public now or becomes public later. Withdrawal leaves the name reserved
and cannot recall downloaded copies.

The CLI prints the target and request ID on stderr before sending. If the
outcome is unknown, repeat the command with the original arguments, account
and credentials, adding `--request-id "$REQUEST_ID"`. A recorded promotion
can be replayed even after the source expires. With `--json`, stdout holds
the saved asset ID as `{"id": 91}`, for example. Use `gp release assets 7 17`
to check current availability.

## Inspect and delete YAML Actions caches

Repository members can list dependency caches and check how much of
the budget they use. These examples use repository 7.

```bash
gp actions cache usage 7
gp actions cache list 7
```

Usage includes all pages. Each upload in progress reserves the full
entry limit. To see older entries, use the next command printed by
`list` or pass the `next` ID from `--json` as `--before ID`.

As an administrator, check the entry’s numeric ID, key, scope and
version before deleting it. For example, to remove cache ID 81, run
`gp actions cache delete 7 81 --confirm`. A later job may need to
rebuild those dependencies. A save or restore protects the entry for
ten minutes. If a job used it since you checked, list the entries
again to see the new deadline.

The CLI prints the request ID on stderr before sending. If the outcome
is unknown, keep the same server, account and credentials. Use the
original cache ID even if the same key appears under a new ID.

```bash
gp actions cache delete 7 81 --confirm --request-id "$REQUEST_ID"
```

A replay returns the recorded deletion. With `--json`, the receipt
on stdout is `{"id": 81}`. The replacement remains available.

## Manage YAML Actions variables

Members can list names, sizes, versions and authors. Use `show` to read
one value. Members can see these values and jobs may log them. Keep
sensitive data in [secrets](../wiki/actions.md#secrets).

```bash
gp actions variable list 7
gp actions variable show 7 REGION
gp actions variable list 7 --environment Staging
gp --json actions variable show 7 REGION --environment Staging
```

The terminal quotes values so that line endings and spaces are visible.
JSON includes the complete value on `show`. Each command reads one scope.
An environment can have a different value under the same name.

Administrators supply a regular UTF-8 file with 1 to 49,152 bytes and
no NUL character. The CLI preserves the final newline, if present.
To create a repository variable use version zero. To replace or delete
it, use its current version. For all environment changes use the
environment version from the scoped list. Changing an environment
invalidates jobs waiting for its approval.

```bash
gp actions variable set 7 REGION --file ./region.txt --version 0
gp actions variable set 7 REGION --file ./region.txt --environment Staging --version 12
gp actions variable delete 7 REGION --version 15 --confirm
```

Versions can skip numbers. Check the list before making another change.
The CLI prints the request ID and, for `set`, the file’s SHA-256 on stderr
before sending. If the reply is lost, keep the same server, account,
name spelling, scope and version. For example, to retry the creation above,
use the original file, request ID and digest.

```bash
gp actions variable set 7 REGION --file ./region.txt --version 0 \
  --request-id "$REQUEST_ID" --sha256 "$SHA256"
```

A changed file fails locally. To retry a deletion, repeat the confirmed
command with `--request-id "$REQUEST_ID"`. A replay can return an earlier
receipt even if someone has since recreated the variable.

## Manage YAML Actions secrets

Members can list metadata for one scope. The environment list shows
both the current environment version and the version of each secret.
No command reads back a stored value.

```bash
gp actions secret list 7
gp actions secret list 7 --environment Staging
```

To change a secret, use an administrator’s unrestricted account token.
Use HTTPS except on a local loopback server. Supply the exact username
with `--confirm-account`. The CLI checks the account with the server before
reading input. A repository writer without administrator access cannot
change a secret.

For `set`, redirect non-terminal standard input from a protected source.
The following examples assume the input already exists in a private
file. The CLI reads up to 49,152 UTF-8 bytes, including any final newline,
and rejects empty input, NUL and oversized values. Input must finish
within 15 seconds. Keep the value out of command arguments.

```bash
gp actions secret set 7 DEPLOY --version 0 --confirm-account lab \
  --value-stdin < "$PRIVATE_INPUT"
gp actions secret set 7 DEPLOY --environment Staging --version 12 \
  --confirm-account lab --value-stdin < "$PRIVATE_INPUT"
gp actions secret delete 7 DEPLOY --version 15 --confirm-account lab --confirm
```

Use zero to create a repository secret or the secret’s current version
to replace or delete it. For every environment change, use the current
environment version. These changes invalidate jobs waiting for approval.

Before sending a write, the CLI prints the target and request ID on
stderr. If the outcome is unknown, keep the same account, repository,
scope, name spelling and version. Supply the original input again for
a save. For example, to retry the first command above, run

```bash
gp actions secret set 7 DEPLOY --version 0 --confirm-account lab \
  --value-stdin --request-id "$REQUEST_ID" < "$PRIVATE_INPUT"
```

A changed input cannot recover the original receipt. A refused retry
leaves the original outcome unresolved. A successful retry can describe
an earlier version, so check the list before making another change.

## Manage YAML Actions environments

Repository members can inspect the rules and version for an environment.
Names compare case-insensitively. Use the spelling from the list when
you review a change.

```bash
gp actions environment list 7
gp actions environment show 7 Production
```

Administrators can create an environment with version `0`. To replace one,
use the version from `show`. Saving replaces all rules and fails jobs still
waiting for approval. Specify up to six reviewers with repeated `--reviewer`
options, or use `--no-reviewers`. The timer accepts 0 to 43,200 minutes.
The branch policy can be `all`, `protected` or `selected`. Only `selected`
takes patterns. Quote globs so the shell passes them unchanged.

```bash
gp actions environment set 7 Production --version 12 --wait-timer 15 \
  --reviewer sam --branch-policy selected --pattern 'branch:release/*' \
  --pattern 'tag:v*' --confirm
```

Omitting the receiver preserves its saved revision. Add `--receiver builds`
to select the current operator settings for that destination, even if the
name is unchanged. Use `--clear-receiver` to remove it.

Deleting an environment removes its variables and secrets. Check the current
version before confirming deletion.

```bash
gp actions environment delete 7 Production --version 18 --confirm
```

If you lose the reply, repeat the exact command with
`--request-id "$REQUEST_ID"`. Keep the account, server, name spelling,
version and the order of reviewers and patterns unchanged. The receipt
can describe an earlier change. Check the current rules separately.

## Inspect YAML Actions deployments

Repository members can list deployments and inspect one by its deployment
ID. The first number identifies the repository. Use the cursor from the
previous page with `--before` and repeat the same environment filter.

```bash
gp actions deployment list 7 --environment Production
gp actions deployment list 7 --environment Production --before 93
gp actions deployment show 7 42
gp --json actions deployment show 7 42
```

Check **Job outcome (server)** separately from the receiver result. A job
can succeed and the deployment can still fail if the receiver rejects it.
A job report is progress supplied by the workflow. The receiver history
shows delivery attempts, ledger checks and any administrator resolution.
These commands read saved records without contacting the receiver.

Terminal output shows the last 40 statuses in chronological order and
shortens long descriptions and URLs. Use `--json` for the complete record.

## Review pending Actions jobs

Run `gp actions deployment pending 7 81` to see the latest attempt of run
81 in repository 7. Check each job and matrix cell, the timer, expiry and
your eligibility. A gate ID identifies one pending review. Use the IDs
from this list even if the job has no deployment record.

A listed reviewer can decide with read access. The person who started the
run or the current attempt cannot review it. Select all pending gates for
each named environment. Members can see review comments in deployment
history. Keep sensitive information out of the optional comment.

For example, to approve both pending gates for Production, run

```bash
gp actions deployment approve 7 81 --environment Production \
  --gate 16 --gate 17 --comment "Release checks passed" --confirm
```

To reject those gates instead, run

```bash
gp actions deployment reject 7 81 --environment Production \
  --gate 16 --gate 17 --comment "Missing release notes" --confirm
```

Check each result. A gate can expire before your decision reaches the
server. An approved job must still wait for any remaining timer.
Rejection fails the affected jobs.

If you lose the response, repeat the same command with the printed
`--request-id`. Keep the original spelling, option order and comment.
A replay can return an earlier attempt’s receipt. List the pending gates
again before making a new decision.

## Publish a workflow

The `gp workflow` commands below manage native JSON workflows.

Repository members can inspect [workflows and runs](../wiki/runs.md),
including logs. Use the owner's unrestricted account token to validate,
publish or disable a workflow. These examples use repository 7. Replace
8 with the workflow revision ID returned by publication.

Save a UTF-8 definition as `tests.json`. This example runs the test suite
on demand on `main` and on pull requests targeting `main`.

```json
{
  "branch": "main",
  "triggers": ["manual", "pull"],
  "interval": 0,
  "steps": [
    {"name": "unit", "argv": ["/usr/bin/python3", "-B", "-m", "unittest"], "seconds": 30}
  ]
}
```

Use version 0 for a new name. For a replacement, use its latest version
from `workflow list`. Review the target, triggers, expanded commands and
time budget from validation before publishing. Validation reserves nothing.

```bash
python3.13 cli/gp.py workflow list 7
python3.13 cli/gp.py workflow validate 7 tests --version 0 --file tests.json
python3.13 cli/gp.py workflow publish 7 tests --version 0 --file tests.json
python3.13 cli/gp.py workflow show 7 8
python3.13 cli/gp.py workflow history 7 8
```

gp reads the file once and sends its exact contents. The 16 KiB limit
includes whitespace. Before publication gp prints the request UUID and
SHA-256 to stderr. To recover a lost response, repeat the same command
with `--request-id "$UUID" --sha256 "$DIGEST"` from that notice.
Even a change to the line endings causes exit 2 before transmission.

A step such as `{"uses":6}` pins a published revision with no triggers.
While revision 6 is current, `python3.13 cli/gp.py workflow disable 7 6`
disables the workflow and blocks its callers. Publishing a replacement
leaves callers pinned. Update and republish the callers to use it.
Branch and PR scans observe the latest tips and can miss intermediate
changes. Scheduled workflows use UTC.

## Request a run and inspect its output

Writers can submit the current branch tip or an open same-repository PR. For a branch,
set `OID` to the full lowercase commit ID on the workflow's branch.
For a PR, take the generation and both tips from the same
[`pr review` response](#review-a-specific-comparison). The runner tests
the PR head. A moved tip requires a new review and submission.

```bash
python3.13 cli/gp.py workflow dispatch 7 8 --oid "$OID"
python3.13 cli/gp.py pr run 7 42 8 --generation "$G" --base-oid "$BASE" --head-oid "$HEAD"
python3.13 cli/gp.py pr runner-checks 7 42
python3.13 cli/gp.py run list 7 --name tests --trigger pull --ref fix/http --status waiting
python3.13 cli/gp.py run show 7 51
python3.13 cli/gp.py run artifacts 7 51
python3.13 cli/gp.py run download 7 51 52 --output ./guide.md
python3.13 cli/gp.py run logs 7 51 --step unit --find 'AssertionError' --context 3
python3.13 cli/gp.py --json run logs 7 51
```

A receipt confirms admission. Use its run ID in place of 51 to check
progress. An operator must enable the worker. Run filters combine exact
matches. For PRs `--ref` selects the head branch. Pass `--before ID` to
`run list` or `workflow history` with the previous page's `next` value.

For a [declared output](../wiki/runs.md#private-workflow-artifacts),
replace 52 with the artifact ID from the list. Choose a new output path.
gp checks the size and SHA-256 before saving. Membership is required
even on public repositories. A space artifact also requires a current
space role and an unrestricted account token. Space viewers without
repository membership can download through **Spaces → Files**.

Logs appear after cleanup and final permission and source checks. gp
searches locally for a case-sensitive literal of 1 to 200 characters.
Line numbers start at 1 within each step. Matches link to the selected
line and show two lines of context on each side by default. Choose 0 to
10 with `--context`. Human output escapes controls and marks truncated
or expired logs. With `--json` omit all log filters to get the complete
response. Treat the decoded text as untrusted. Logs expire after 30 days.

Use `python3.13 cli/gp.py run cancel 7 51` to request cancellation. Check
`run show` until the worker stops. Only the operator can resolve
`recovery_required`. After a terminal result, `python3.13 cli/gp.py run rerun 7 51`
requests a new attempt on the same revision and source. Both must still
be current. Branch reruns require the manual trigger even after a scan,
schedule or external dispatch.

### Require runner checks before merging

Use the owner's account token. Read the current version before each edit.
The policy and workflow requirements share that version.

```bash
python3.13 cli/gp.py workflow requirements 7 --branch main
python3.13 cli/gp.py workflow require 7 --branch main --version 4 --workflows tests
```

Choose up to 16 distinct enabled pull workflows for the protected branch,
separated by commas. Only the latest applicable PR run for each name
counts. A new waiting attempt immediately supersedes an older success.
Manual reports cannot satisfy a runner requirement. To remove protection,
first clear the list with `--workflows ''`, then read the updated version
for `policy remove`. If the server lacks automation routes, those requests
return `404 not_found`. Review, policy and token commands work independently.

### Dispatch from another system

The owner creates and revokes dispatch tokens in the browser on Account.
With an unrestricted account token, `python3.13 cli/gp.py auth dispatch-tokens`
lists token IDs, repository IDs, workflow revisions and issuance UUIDs.
The secret appears only once in the browser.

Set `GIT_PLATFORM_TOKEN` to a dedicated dispatch token only for
`workflow dispatch`. Supply the commit separately. The token requires
the external trigger and works only for its repository and revision.
It cannot read runs or logs. **Retry dispatch with the original credential.**
The same request UUID with another dispatch token or an account credential
can admit a separate run.

## Send repository events to an approved service

Use an unrestricted owner token for all `hook` commands. Start with
`python3.13 cli/gp.py hook list 7`. Check the destination name and hostname
before sharing events. If configuration is absent or invalid, ask the
operator to check it. You can still inspect history and remove subscriptions.

Run `python3.13 cli/gp.py hook extensions 7` to check each service's
version, purpose and permitted events. Match its name and full revision
against `hook list`. Refresh both if they differ. For the
[release notifier](../wiki/extensions.md), select only
`--events release.published`. The server checks permissions even for
older clients. Older servers without extension discovery still support
ordinary hooks if `hook list` succeeds.

Copy the generation, exact HTTPS origin and full revision from the selected
destination. Set `REVISION` to that 64-character value. Confirm the repository's
current visibility and visibility version in the same response. For example,
to share issue openings and merges with the listed service, run

```bash
python3.13 cli/gp.py hook subscribe 7 builds --generation 2 \
  --origin https://builds.example.org --revision "$REVISION" \
  --events issue.opened,pull.merged --visibility private --visibility-version 2
```

The receiver gets the delivery UUID, event, time, repository and subject IDs,
and a commit ID when applicable. Names, messages, files, logs and account
data stay private. Choose each event at most once. The other choices are
`pull.opened`, `release.published` and `run.completed`. A run completion
doesn't reveal its result. Declared automation skips opening events.

Use the integer subscription and delivery IDs in these commands. The
delivery UUID identifies the same event across transmission attempts.

```bash
python3.13 cli/gp.py hook deliveries 7 --hook 3 --status waiting
python3.13 cli/gp.py hook show 7 26
python3.13 cli/gp.py hook retry 7 26 --attempt 1 --confirm-duplicate
```

A receiver may have acted even if the result is uncertain or it returned
an error. `hook retry` advances a waiting retry after attempt 1, 2 or 3.
It leaves transmission to the worker and keeps the same delivery UUID.
There are at most four attempts within 24 hours of the event. For
`delivery_unavailable`, read the delivery again. If `hook list` reports
missed events, reconcile the receiver's state from the last known good
point. The service won't backfill skipped events.

Run `python3.13 cli/gp.py hook remove 7 3` to stop new attempts. An event
already in transit may arrive. History remains available under the old
hook ID. To replace a subscription, remove it, review `hook list` again
and confirm the new destination with a separate subscription.

## Declare and review automated contributions

Run `python3.13 cli/gp.py contribution policy 7` first. The default
`hold` keeps proposals private until an owner accepts them. `allow`
publishes immediately and `decline` refuses new submissions with
`automation_declined`. Only an unrestricted owner can change the mode.
For example, `python3.13 cli/gp.py contribution set-policy 7 allow --version 0`
requires policy version 0. Existing proposals stay pending.

Check the current policy and audience before submitting. These examples
assume policy version 0 and private visibility version 2. Publication
shows your username and the declared tool. Tool names match
`[a-z0-9][a-z0-9_-]{0,31}`. Use a token with `can_collaborate` for an issue
or `can_push` for a pull request. Revoking that token prevents approval.
Browser proposals survive logout and expiry, but a password change or
recovery prevents approval.

```bash
python3.13 cli/gp.py contribution submit 7 issue --tool formatter \
  --title 'Add formatting checks' --body 'Check new source files.' \
  --visibility private --visibility-version 2 --version 0
python3.13 cli/gp.py --json tree 7 --ref main
python3.13 cli/gp.py --json tree 7 --ref format
```

Review the changes and set `BASE_OID` and `HEAD_OID` to the full lowercase
`oid` values for `main` and `format`, respectively. Use both exact branch
names and tips. Omitting `--body` sends an empty string for either kind.
These commands read no input from stdin.

```bash
python3.13 cli/gp.py contribution submit 7 pull --tool formatter \
  --title 'Format the parser' --visibility private --visibility-version 2 --version 0 \
  --base main --base-oid "$BASE_OID" --head format --head-oid "$HEAD_OID"
python3.13 cli/gp.py contribution list 7 --state pending
python3.13 cli/gp.py contribution show 7 27
```

The receipt identifies the submission. Read it again with `contribution show`
for its current state and eventual issue or PR number. Owners see all
submissions. Other members see their own while they retain the corresponding
submission right. For both `contribution list` and `hook deliveries`, keep
the filters and add `--before ID` using the previous page's `next` value.

Review the private body and any pins before deciding. An unrestricted owner
can publish with `python3.13 cli/gp.py contribution decide 7 27 accept`.
To reject it or withdraw your own pending submission, use
`python3.13 cli/gp.py contribution decide 7 27 reject`. The decision is final.
If approval fails with `contribution_stale`, the owner can still reject it.
Check `contribution show` after a decision or a replay.

```bash
python3.13 cli/gp.py contribution attribution 7 pull 43
python3.13 cli/gp.py --anonymous contribution attribution 8 issue 1
```

Attribution follows the published subject's visibility. Only this integration
command supports `--anonymous`. A null tool means nobody declared automation.
If the route returns `404 not_found`, attribution is unknown. Ordinary issue
and PR commands work independently.

For a lost response, [retry the identical write](#recovery-and-automation)
with the original credential, UUID and flags. For `visibility_changed`,
`destination_changed`, `policy_changed` or `revision_changed`, check the
affected settings or tips again before confirming a new request with a new UUID.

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
from the head. For the [sample patch](../wiki/fixtures/change.diff), old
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

## Attach a file to a saved discussion

Save the issue, pull request or message first. An upload failure leaves
that text in place. Only members can read attachments, even on a public
repository. Anyone may see the surrounding text if the owner publishes
the repository.

```bash
python3.13 cli/gp.py attachment add 7 issue 1 recording.webm
python3.13 cli/gp.py attachment add 7 pull 42 build.bin --target reply --target-id 9
python3.13 cli/gp.py attachment list 7 pull 42
python3.13 cli/gp.py attachment download 7 pull 42 51 --output ./review.bin
```

The default target is the issue or pull request itself. To attach to a
saved message, pass both `--target` and `--target-id`. Use `issue_comment`
on an issue, or `comment`, `thread` or `reply` on a pull request. The ID
belongs to the saved message. An explicit `issue` or `pull` target takes
the discussion number. You need permission to collaborate to add a file.
A repository read token can list and download attachments.

## Find a tag and browse its source

Git manages tags. You can look up a tag even if nobody published a
release. Use the exact name, including case and slashes. If the list
exceeds 1,000 entries, use `tag show` directly.

```bash
python3.13 cli/gp.py tag list 7
python3.13 cli/gp.py --json tag show 7 build/v1
TAG_OID=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
python3.13 cli/gp.py tag tree 7 build/v1 --oid "$TAG_OID"
python3.13 cli/gp.py tag blob 7 build/v1 --oid "$TAG_OID" --path notes.txt
```

Replace the example `TAG_OID` with the raw `oid` from `tag show`. An
annotated tag can point through other tags to a different `commit`.
Tree and blob results show that commit. The tree starts at the root
unless you pass `--path`. A branch with the same name has no effect.
Tags pointing to trees or blobs remain visible but have no commit to
browse. On `revision_changed`, look up the tag again and review its new
target. The `release_id` is null unless both the name and raw OID match.

## Publish a release and add assets

Use an unrestricted account token with push access. Check the repository
audience and tag before publishing. Supply a nonblank title of up to
200 characters. Notes default to empty and allow 16,000 characters.

```bash
python3.13 cli/gp.py repo show 7
python3.13 cli/gp.py release publish 7 build/v1 --oid "$TAG_OID" --visibility private --title 'First build' --notes 'Includes the retry fix.'
python3.13 cli/gp.py release list 7
python3.13 cli/gp.py release show 7 8
python3.13 cli/gp.py release upload 7 8 build.bin --visibility private
python3.13 cli/gp.py release assets 7 8
python3.13 cli/gp.py release download 7 8 52 --output ./release.bin
```

Publish the notes once. Use the returned release ID, here `8`, to add
each asset separately. The upload returns a file ID, here `52`. If an
upload fails, retry just that upload.

## Publish or download a generic package

Each name and version identifies one file. Start both with a lowercase
ASCII letter or digit. The remaining characters can also include dots,
underscores and hyphens. Each part allows up to 64 characters. Use the
exact branch or tag name and its raw OID. For a branch, copy the OID
from `branches 7` using a credential with repository read access.

```bash
BRANCH_OID=7777777777777777777777777777777777777777
python3.13 cli/gp.py package publish 7 relay 1.0.0 build.bin --kind branch --ref fix/http --oid "$BRANCH_OID" --visibility private
python3.13 cli/gp.py package list 7
python3.13 cli/gp.py package resolve 7 relay 1.0.0
python3.13 cli/gp.py package show 7 9
python3.13 cli/gp.py --json package download 7 9 --output ./relay.bin
```

The package ID `9` selects the download. Its file has a separate ID,
here `53`. Release and package details show whether the original ref is
current, moved or missing. Downloads remain available after a ref moves
or disappears. The recorded commit tells you which source the publisher
selected. It cannot prove which code produced the file.

### Use a dedicated package token

Issue and revoke package tokens on Account. With an unrestricted account
token, run `python3.13 cli/gp.py auth package-tokens` to find a token by
its issuance UUID after a lost response. This lists metadata only.

Set `GIT_PLATFORM_TOKEN` to a dedicated token for `package` commands only.
The `download` scope allows reads in one repository while you remain a
member. The `publish` scope also allows uploads while you have push access.
An unrestricted account token with push access can publish too. Ordinary
repository tokens cannot publish releases, assets or packages. A dedicated
token cannot inspect tags, branches, account settings or repository details.
Supply the source OID and audience separately to a publishing job.

## Confirm publication and retry transfers

`--visibility private` or `--visibility public` confirms the audience for
each release, asset and package without prompting. Public files are open
to anyone. Private assets and packages become public when the owner
publishes the repository. Readers can keep copies. If the server reports
`visibility_changed`, review the new audience and submit a new request
only if you agree. A tag name can have one release. Asset names within
a release are case-sensitive. On `publication_exists`, choose a new
tag, asset name or package version. Withdrawal keeps the name reserved.

Upload a regular file from 1 byte through 16 MiB. The proposed name
defaults to its basename. Override it with `--filename NAME`. Use 1 to
120 ASCII letters, digits, dots, underscores, spaces or hyphens. Start
with a letter or digit and avoid a trailing dot or space. The server
allows 4,096 active files and 1 GiB per repository, with 128 MiB for
each contributor's discussion files in that repository.

Before sending any file, gp prints the filename, UUID and SHA-256 to
stderr. A timeout or interruption can leave a successful upload without
a receipt. Repeat the original command with both values from stderr.
Keep the file bytes, filename, target, visibility and source unchanged.
For example, to retry the earlier reply attachment, substitute your
original UUID and digest for these sample values.

```bash
python3.13 cli/gp.py attachment add 7 pull 42 build.bin --target reply --target-id 9 \
  --request-id 79d349a4-edec-4dda-a140-86dedf5c49df \
  --sha256 ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad
```

Any file upload with `--request-id` requires `--sha256`, even on the
first attempt. You can also supply the digest alone to check the file.
If the lowercase digest differs, gp exits with code 2 before sending
anything. A successful write with `--json` prints just the ID receipt.

Choose a new local file with `--output PATH` on a filesystem that supports
hard links. gp refuses stdout, existing paths and symlinks, including
symlinks in parent directories for both uploads and downloads. It checks
the received length and SHA-256 against the headers and metadata before
saving a private file. If another writer creates the destination first,
gp leaves it alone. With `--json` a download prints only verified file
metadata, including the target for a discussion file.

For a withdrawn file, give the operator the repository ID, file ID and
SHA-256. The metadata and previous downloads remain. A withdrawal during
download returns `file_removed` and leaves no partial file.

Attachment, release, asset and package lists use the same `--before ID`
pagination as `auth package-tokens`. For the full wire format, see the
[distribution contract](../wiki/distribution.md).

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

Receipt-based writes print their UUID to stderr before sending.
`repo create` without `--mode`, local previews and Git pushes have no UUID.
If a receipt is missing, repeat the **identical** command as the same
account with `--request-id UUID` using the original UUID.
For workflow dispatch, keep the exact credential. You can also supply
a fresh UUID on the first attempt. File uploads, `advice share` and `workflow publish`
require the matching `--sha256` with an explicit UUID. Changing the target
or payload of a saved submission gives `request_id_conflict`. Omitting the
flag generates a new UUID and can create a duplicate. The client never
retries a write automatically. A replay acknowledges the original request,
even after another change. The server checks current permissions before
replay. Refresh with
`repo show`, `access list`, `issue show`, `pr threads` or `notifications list`
to see current state. Use a new UUID for every new action. After an
uncertain `repo create` without `--mode`, check `repo list` before retrying the same name.

Put `--json` before the command to receive the [API response](../wiki/contract.md)
on stdout. Human output escapes control characters and preserves line breaks
in previews and discussion bodies. Use JSON for exact text. Treat decoded
values as untrusted. A failed request leaves stdout empty. If a follow-up
read fails after acknowledgement, gp keeps the receipt. With `--json`,
stderr has one JSON object per line. This includes the visibility preview
when applicable, the `request_id` notice and any error with `code`,
`detail` and, when available, HTTP `status`. The notice includes a
`warning` for stars, confirmed public pins, biography changes, renames, forks, attachments and
publications. Mirror, hook and contribution writes also carry a warning. File uploads
also include `sha256`. Private space notices omit the filename.

| Exit | Meaning |
| --- | --- |
| 0 | Success, including empty lists and non-text preview states |
| 1 | HTTP rejection, redirect or withdrawn file |
| 2 | Invalid arguments or configuration |
| 3 | Transport failure, invalid success response or failure to save a verified file |
| 130 | Interrupted during a request, Git operation or download |

Binary uploads and content downloads have a 60-second deadline. Ordinary
JSON requests allow 15 seconds per socket operation and 30 seconds for the
exchange. Requests are limited to 1 MiB of JSON. JSON response limits are 224 MiB
for pull lists and discussions, 8 MiB for other successes and 64 KiB for
error details. Use positive decimal IDs and line numbers of 1–18 digits
without leading zeroes. The API allows 200 characters per title, 16,000
per PR description or general comment, 1,000 list entries or general
comments, 500 changed paths and 512 KiB per preview.
Binary, unsupported and oversized previews report their kind without text.
The [collaboration API](../wiki/collaboration.md) allows 4,000 characters
per issue description, issue comment, thread or reply, 1,000 issues per
repository, 100 comments per issue and 100 thread messages per PR including
replies. Anchors allow 1,024 UTF-8 bytes per path and 1,000 characters per line.

The isolated HTTP and HTTPS tests use OpenSSL to generate disposable
certificates for loopback listeners. Run them with
`uv run --no-project --python 3.13 python -m unittest discover -s cli/tests`.
