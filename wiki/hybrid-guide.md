# Sharing private work in a Hybrid repository

Choose **Private** if everyone should need project access to read the code.
Choose **Public** if all Git history belongs in a public clone. Choose
**Hybrid** when the project is public and some work needs a smaller audience.
The owner chooses the mode during creation or in **Settings → Access**.
**Private** is the default.
Only Hybrid repositories send pushes through the extra gateway.
See the [gp examples](../cli/README.md#share-private-work-in-a-hybrid-project)
for the same workflow from the terminal.

## What a public clone receives

If you switch from Public to Hybrid, existing clones keep their URL
and history. Fetching from that URL gives you public changes, including
files published from a space. Even the owner needs the private URL to
fetch work from a space.
A person who has already downloaded a file can keep it after losing access.

For a project that already has private history, start a fresh Hybrid project
unless you intend to publish the ordinary project's entire history. That
includes deleted Git files. Read the publication confirmation carefully.
A later visibility change cannot recall a public copy.

## Share one file

1. Open **Spaces** and create an empty space without a base branch. Give it
   a name that distinguishes the audience, such as *Release reviewers*.
2. Preview the named accounts or project team. Check the actual list before
   confirming. Give people who only need a download the Viewer role.
3. Open **Files** and check the audience beside the upload. Select the
   file and send it. A recipient can verify the download against its SHA-256.

For a [workflow output](runs.md#private-workflow-artifacts), the owner
can copy the declaration under **Files → Private workflow artifacts**.
Add it to the command that writes the file. The command still builds
from the ordinary repository. Only space readers can download the result.
Check the audience again after any membership change and update the
workflow with the new version before the next build.

Everyone invited later can read all retained work in that space, including
unexpired workflow artifacts, prior commits, deleted Git files and review
conversations. To share just one existing upload with a different group,
create a second empty space and confirm the copy after checking both
audiences. Each copy has its own withdrawal action.

The project owner can appoint a current writer as a co-maintainer. That
person can create spaces and manage the ones assigned to them. Other project
writers have no automatic access. The owner always has access to active
spaces. A team invitation includes its reviewed members. Removing a member
withdraws that seat. Check for other seats if they should lose all access.
Adding them back to the team requires a fresh invitation to the space.

## Push and review a private branch

For this example, create a space from a public `main` branch that has
at least one commit. The space gets a copy of that branch. If you started
with an empty space, [push an initial commit](#start-with-an-empty-space)
first.

In the space, check who can read your work and which files can be
published automatically. Issue a space token with write access.
Set `SPACE_URL` to the private clone URL shown in the space. Keep the
token out of the URL and the command line. When Git prompts you, enter
your account name and use the space token as the password.

Clone into a new directory, separate from your public checkout.

```sh
git clone -c credential.useHttpPath=true "$SPACE_URL" release-review
cd release-review
git switch -c candidate
```

Make and commit your changes, then run `git push -u origin candidate`.
Open a pull request **inside the space** from `candidate` into `main`.
Merging there keeps the change private. Use a separate source branch
for any automatic publication rule.

If the audience or publication rules change, review the new terms and
renew consent on the existing write token. You can still fetch while
writes are paused. If you lose access, you'll need a new grant and token.

### Start with an empty space

An empty space has no branch to review. Use its private clone URL and
write token as described above. Create a new directory for the checkout,
then push the first commit to `main`.

```sh
mkdir private-review && cd private-review
git init -b main
git config credential.useHttpPath true
git remote add origin "$SPACE_URL"
printf '%s\n' 'Release review' > README.md
git add README.md
git commit -m "Start release review"
git push -u origin main
git switch -c candidate
```

You can now commit changes on `candidate`, push that branch and open a
private pull request against `main`.

## Share future edits automatically

Suppose the public branch is `main` and the space has a branch called
`candidate`. Both have identical copies of `README.md`. The owner can
approve a rule for that file and name Ben as a writer who may publish
changes. Ben reviews the rule once. When he pushes an edit to the README
and a new internal budget together, the space keeps his original commit.
A new public commit contains the README edit with a public parent. The
budget and the private commit message stay in the space.

**The complete selected file becomes public before the public PR merges.**
A rule cannot tell whether a sentence in the README is confidential.
The files must match at activation. Check the actual contents before
every edit. Use a different branch for work you want to keep private.

Check the status after pushing. A successful private push confirms that
the original branch advanced. Public delivery has its own result.

| Result | What to do |
| --- | --- |
| Private or unchanged | No new public revision was needed. |
| Pending | Check again before resubmitting anything. |
| Held | Review the reason privately. A changed destination or a possible move across the selection can pause a rule. Start from a matching baseline and confirm a fresh rule. |
| Authorized or installed | Treat the approved bytes as public even if there is no PR link yet. Ask the operator to finish recovery. |
| Published | Open the public PR to see exactly what readers can fetch. |
| Recovery required | Ask the operator to check the recorded decision. Avoid another push until the result is known. |

When leaving Hybrid, the owner must account for every active space.
Sealing retains the work separately and suspends access. Returning to
Hybrid requires an explicit restore and new sharing decisions.

## Current limits

- New Hybrid projects start with direct public pushes disabled. In
  **Settings → Access**, the owner selects public branches and paths
  under **Replace public write scope**. Each writer must acknowledge that
  scope. For an empty project, allow the first public branch and its
  initial files before pushing.
- Push one branch at a time. Branch updates must fast-forward. The gateway
  accepts up to 256 new commits with linear history and 50,000 regular files
  per tree. It refuses tags, branch deletions, symlinks and submodules.
- A single Git transfer or initial copy of a public base must fit within
  64 MiB. Incremental pushes can grow a repository past that size. A fresh
  clone that needs a larger pack can fail. Standalone uploads allow 16 MiB.
- Rules select literal paths or directory prefixes ending in `/`. Automatic
  publication supports UTF-8 text. Additions and deletions each require
  explicit permission. The optional `gp space preview` has a 1 MiB text limit.
- Hybrid projects cannot accept incoming fork PRs. On the public side,
  only PRs created by publication rules can merge through the platform.
  Private reviews and merges stay within their space.

## Operator checklist

The [standard installation](../README.md#install-and-start) supports Hybrid
automatically. Setup creates `format-2/platform.sqlite3` inside the data
directory. Leave the top-level `platform.sqlite3` directory in place.
It blocks software that doesn't understand Hybrid storage. Keep all
stores on the same filesystem.

1. Keep the database, public Git stores, private stores and pending work
   together in every offline backup. Never serve the data directory as
   static files. Only the application should route Git requests.
2. Keep services stopped during the [offline restore](../TECHNICAL.md#restore-an-offline-copy).
   From `backend/`, run `uv run --locked python manage.py disarm_spaces`.
   Then run `uv run --locked python manage.py reconcile_spaces REPO_ID`
   for each affected project.
   Resolve any conflicting evidence before reopening. Treat a previously
   authorized export as potentially public. Review access and publication
   rules with the owner before allowing further sharing.

See the [API and CLI contract](space-api.md) and
[storage and recovery design](private-spaces.md#durable-result-and-recovery).
