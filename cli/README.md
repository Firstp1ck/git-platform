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

## Recovery and automation

Each `pr create` and `pr comment` prints its UUID to stderr before sending.
If the outcome is unknown, repeat the **identical** command as the same
account with `--request-id UUID` using that UUID, even after a push. You
can also supply a fresh UUID on the first attempt. Changing the target or
payload of a saved submission gives `request_id_conflict`. Omitting the
flag generates a new UUID and can create a duplicate. There are no automatic
retries. After an uncertain `repo create`, check `repo list` before retrying
the same name.

Put `--json` before the command to receive the [API response](../docs/contract.md)
on stdout. Human output escapes control characters and preserves line breaks
in previews and discussion bodies. Use JSON for exact text. Treat decoded
values as untrusted. Errors leave stdout empty. With `--json`, stderr has
one JSON object per line, including the initial `request_id` notice for review
writes and any error with `code`, `detail` and, when available, HTTP `status`.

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
error details. The API allows 200 characters per title, 16,000 per body,
1,000 list entries or comments, 500 changed paths and 512 KiB per preview.
Binary, unsupported and oversized previews report their kind without text.

Run the isolated HTTP tests with
`uv run --no-project --python 3.13 python -m unittest discover -s cli/tests`.
