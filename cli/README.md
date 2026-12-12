# Review local repositories with gp

Run from the checkout root on Linux with Python 3.13. The client uses only
the standard library. In Bash, read your operator-issued token without
putting it in a command argument or shell history.

```bash
read -rs -p 'Git platform token: ' GIT_PLATFORM_TOKEN
echo
export GIT_PLATFORM_TOKEN
export GIT_PLATFORM_URL=http://127.0.0.1:8000
python3.13 cli/gp.py repo list
```

The URL above is the default. Set the port to match your trusted local
server. The client accepts only HTTP on literal `127.0.0.1` with an explicit
port. It ignores proxies and refuses redirects. Run `unset GIT_PLATFORM_TOKEN`
when finished. Keep tokens out of clone URLs.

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

A reader can comment. Opening a pull request requires owner or writer access.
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

Readers can open issues and comment. The CLI lists all issues by default.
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

Replace 5 with the returned thread ID. Readers can start threads and
reply, even after resolution or a push. A reply leaves the state unchanged.
The thread starter, a writer or the owner can resolve and reopen a thread.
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
notification ID for Done and Restore. The repository ID, issue or PR number
and optional thread ID identify the discussion.

## Recovery and automation

Every write except `repo create` prints its UUID to stderr before sending.
If the outcome is unknown, repeat the **identical** command as the same
account with `--request-id UUID` using that UUID, even after a push. You
can also supply a fresh UUID on the first attempt. Changing the target or
payload of a saved submission gives `request_id_conflict`. Omitting the
flag generates a new UUID and can create a duplicate. There are no automatic
retries. State and link writes acknowledge the original request, even
when replayed after another change. Refresh with `issue show`, `pr threads`
or `notifications list` to see current state. Use a new UUID for every
new action. After an uncertain `repo create`, check `repo list` before retrying
the same name.

Put `--json` before the command to receive the [API response](../docs/contract.md)
on stdout. Human output escapes control characters and preserves line breaks
in previews and discussion bodies. Use JSON for exact text. Treat decoded
values as untrusted. Errors leave stdout empty. With `--json`, stderr has
one JSON object per line, including the initial `request_id` notice for
retryable writes and any error with `code`, `detail` and, when available, HTTP `status`.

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

Run the isolated HTTP tests with
`uv run --no-project --python 3.13 python -m unittest discover -s cli/tests`.
