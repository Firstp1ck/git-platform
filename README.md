# Git Platform

Host Git repositories on one Linux machine. Push with Git, review changes
in the browser or with [`gp`](cli/README.md), and invite contributors to
open discussions and pull requests from their forks.

A **Hybrid** repository lets you keep a project public while a smaller
group works on private branches, files and pull requests. For example,
you can share a release candidate with two reviewers and publish only
approved documentation changes.

Git Platform is in development.

[Set up a server](#install-and-start) · [Sign in](#sign-in) ·
[Create a repository](#create-a-repository) ·
[Operator guide](TECHNICAL.md) · [Development guide](DEVELOPMENT.md) ·
[Compare with GitHub](docs/github-research/feature-comparison.md)

## Main Window

![Repositories sorted by last change, showing each project's owner, visibility, languages and latest activity](docs/screenshots/repositories.png)

Search by owner or repository name. **Stars** lists projects you follow.
**Feed** suggests projects that share languages with your public repositories.

## Install and start

**Upgrading an existing server?** Follow the
[backup and upgrade instructions](docs/deployment.md#upgrade-or-switch-deployments)
before running migrations.

On a new Linux server, first
[configure the data directory and port](docs/deployment.md#before-you-start).
Then follow one of these guides to create the first account and start
Git Platform.

| Method | When to use it |
| --- | --- |
| [Docker Compose](docs/deployment.md#docker-compose) | Recommended for most self-hosted installations. |
| [Native systemd](docs/deployment.md#native-systemd) | Choose this to run repository workflows or manage scheduled jobs with systemd timers. |

For access from another machine, [set up HTTPS](TECHNICAL.md#remote-access)
before anyone signs in. Keep plain HTTP local.

For local development, follow the [development setup](DEVELOPMENT.md#set-up-a-checkout)
and [run the server in the foreground](TECHNICAL.md#create-the-first-account-and-start-the-host).

## Sign in

Each Git Platform server has its own accounts.

- **Joining a team?** Open the HTTPS address your administrator gave you.
  Ask them for an account if you need one.
- **Running Git Platform locally?** Open [http://127.0.0.1:8000](http://127.0.0.1:8000)
  or the address you configured.

Sign in with your username and password. On **Repositories**, you should
see **New repository**.

## Create a repository

Select **New repository**, enter `relay` and keep **Private** selected.
Choose **Create repository** to open the **Code** page. The examples
below use `alice/relay`. Replace `alice` with your username.

| Mode | Who can read the project? |
| --- | --- |
| **Private** · default | The owner and people with direct or team access. |
| **Hybrid** | Anyone who can reach the host can read the public project. Each private space has its own members. |
| **Public** | Anyone who can reach the host can read and clone the project without signing in. |

**Switching from Private to Public or Hybrid exposes the existing Git
history, including deleted files.** It also exposes issues, reviews,
visible discussions, boards, releases and packages. Start a fresh project
if that history must stay private. Changing visibility later cannot recall
clones or downloads.

## Push a branch

Select your username to open **Account → Repository tokens**. Choose
your `relay` repository, select **Write** and confirm with your password.
Save the token when it appears. When Git prompts you, enter your username
and use the token as the password. Keep the token out of URLs and shell
history.

Start outside the Git Platform checkout, **where `relay-demo` does not
already exist**. The example writes `client.py` and assumes Git knows your
author name and email. Copy the clone URL from **Code** and use it in
the `git remote add origin` command below.

```bash
git init -b main relay-demo
cd relay-demo
git config credential.useHttpPath true
git remote add origin http://127.0.0.1:8000/git/alice/relay.git

printf 'def should_retry(response):\n    return response.status >= 500\n' > client.py
git add client.py
git commit -m "Retry server errors"

git switch -c fix/http
printf 'def should_retry(response):\n    return response.status == 429 or response.status >= 500\n' > client.py
git add client.py
git commit -m "Retry rate-limited requests"
git push origin main fix/http
```

Refresh **Code**. You should see both branches. Choose **New pull request**,
set **From** to `fix/http` and **Into** to `main`, enter a title and choose
**Create pull request**.

## Review and merge a pull request

![Pull request comparing fix/http with main, showing the new retry condition for HTTP 429 in client.py](docs/screenshots/pull-request.png)

Select line 2 in **Changed files** to discuss the new retry condition.
The thread stays attached to that revision. If either branch moves,
refresh the comparison and review the new changes.

### Give a reviewer access

In **Settings → General**, grant a person or team **Reader** to browse,
file issues and comment. Give **Writer** to someone who also needs to
push or approve changes. Only writers other than the author can approve
or request changes. Removing one grant leaves other team access in place.
See [account setup and audit history](TECHNICAL.md#give-a-reviewer-access).

### Run the queue

Open **Review and merge** to check approvals, required checks and both
commit IDs. A merge commit keeps both parents. A squash keeps only the
target as its parent. Branch protection can require the queue and blocks
direct pushes and deletion, even by the owner.

An operator [processes the queue](TECHNICAL.md#run-the-queue). Signing out
can block work submitted from that session. A new commit on either branch
requires fresh approvals and checks. [Check the attempt](TECHNICAL.md#check-a-merge-result)
before submitting again after a lost response.

## Share private work in a public project

![The private Release review space with two members, shared files and automatic publication turned off](docs/screenshots/private-space.png)

In a Hybrid project, open **Spaces** and invite named accounts or a team.
Everyone invited can read the space's retained history. For a single file,
start an empty space for its recipients. For code, clone the space into
a separate directory with a space token. Existing public clones continue
to fetch only public work.

The same publication rules apply to `git push` and `gp space push`.
A rule can copy selected files into a public review branch while the
original commit stays private. **The entire selected file becomes public
before merge**, including unchanged lines. Leaving Hybrid seals private
work without publishing it.

Use **Settings → Access** to change repository mode. New Hybrid projects
block direct public pushes until you set the allowed branches and paths.
Hybrid projects cannot receive fork pull requests.
Read the [sharing guide and limits](docs/hybrid-guide.md) before switching
an existing project. Only [older installations](docs/hybrid-guide.md#operator-checklist)
need a separate storage upgrade to enable Hybrid.

## Invite questions and fixes

Members can start **Discussions**. For a public project, the owner can
enable **Settings → Community → Allow outside contributions**. This is
off by default. Signed-in visitors can then ask questions, reply and
submit changes from a direct fork without getting push access. Turning
the setting off leaves published contributions visible.

Use **General** for conversation, **Ideas** for proposals and **Q&A** for
questions. The author or a writer can mark an answer. Writers can close
a topic or hide a post. Hiding an accepted answer clears the selection.
Find replies in **Notifications → Community**.

### Fork or rename a repository

**Fork** copies public branches and tags into a new private repository.
Issues, pull requests and grants stay with the original. If the response
goes missing, check Repositories, then retry or cancel a pending fork in
Account. A pack over 64 MiB cannot be copied. Cancel to free the name.

Owners can rename a repository in Settings. The old name stays reserved
and its Git URL still checks current access. Update your local remote
with the new clone URL. See [fork and rename commands](cli/README.md#rename-a-repository-or-fork-a-public-one).

### Send a change from a fork

Push to your fork and select **Propose upstream**. Check the target
project, branches, commit IDs and changed paths. **Publishing shares
the chosen commit and all its ancestors with upstream readers**, including
deleted files and commit metadata. They can still fetch that history
after closure or a squash. Your fork can stay private.

Later pushes stay in the fork until you choose **Update from fork** and
confirm the new revision. Upstream workflows cannot run on fork pull
requests. A required runner check blocks the merge. See the
[fork submission guide](cli/README.md#propose-a-commit-from-your-fork).

## Keep a copy on another Git server

In **Settings → Mirrors**, choose **Pull** to bring changes here or
**Push** to send them elsewhere. Use **Preserve** for an existing copy.
A deletion, rewrite or independent change stops the update. **Exact**
can replace history and delete previously synced branches or tags.
It requires a separate new, empty destination. Keep the old copy.

A preview contacts the HTTPS server. Approval covers future transfers
of the selected history, including commits reachable only through tags.
Hybrid supports outgoing public history only. [Mirror setup](docs/mirrors.md)
explains connections, schedules, the operator timer and recovery.

## Share a build or a discussion file

Public repositories expose releases and packages to guests. Check the
source and audience first. Browse tags under **Tags**, publish release
notes and assets under **Releases**, or use **Packages** for a file with
a name and version. Moving a tag leaves existing release downloads intact.
The release shows which source changed. Attachments on issues and
pull requests stay member-only even when the surrounding text is public.
Each file can be up to 16 MiB. See [file limits and withdrawal](TECHNICAL.md#file-limits-and-withdrawal).

## Ask a review agent

If enabled, choose **Ask a review agent** under **Review and merge**.
Inspect the exact patch before sending anything to a provider. A failed
request may still cost money. Only `gp advice share` posts the text you
choose to share with members. Advice cannot approve a change or satisfy
a required check. See [review routes and billing](TECHNICAL.md#ask-a-review-agent).

## More workflows

| Task | Guide |
| --- | --- |
| Find work, pin repositories or organize a board | [Search, Stars, Feed and Projects](TECHNICAL.md#find-and-follow-work). Your first public pin can expose your profile and biography. |
| Link an issue to a pull request or discuss a line | [Track a change](TECHNICAL.md#trace-a-change-from-an-issue-to-a-line) |
| Work from the terminal or use multiple accounts | [Use gp](cli/README.md) |
| Run checks on a branch or pull request | [Configure a worker](TECHNICAL.md#run-checks-on-a-branch-or-pull-request). Execution starts disabled. |
| Decide which automated submissions to allow | [Review held contributions](TECHNICAL.md#review-automated-submissions) |
| Notify another service about repository activity | [Configure event delivery](TECHNICAL.md#send-events-to-an-approved-receiver). Even event IDs can disclose private activity. |

## Verification and recovery

Stop the host, workers and timers before taking a [complete backup](TECHNICAL.md#back-up-the-installation).
A restored copy can reactivate old credentials and access. Follow the
[offline restore steps](TECHNICAL.md#restore-an-offline-copy) before
reopening the host.

[Installation checks](DEVELOPMENT.md#verification) · [Developer documentation](DEVELOPMENT.md)

## License

Git Platform is available under the [MIT License](LICENSE).
