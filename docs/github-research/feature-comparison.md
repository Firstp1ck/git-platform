# Git Platform compared with GitHub

Git Platform supports the everyday work of tracking an issue, reviewing a
change and publishing a release. The differences matter most when you
switch between projects, accept changes from forks or run existing CI jobs.

This comparison covers 55 tasks in Git Platform at `c8f678a` and GitHub.com
with its `gh` CLI, as of 13 December 2026. GitHub features can depend on the
plan, repository visibility and account settings. Each rating applies only
to the named task.

| Rating | Tasks | How to read it |
| --- | ---: | --- |
| **Same** | 6 | Both platforms let you complete this task. |
| **Improved** | 10 | Git Platform addresses a specific need from the research. The benefit is relative to that need. |
| **Partly** | 25 | Git Platform covers part of the workflow. The last column explains what you would lose or have to do separately. |
| **Different** | 11 | The platforms make different choices. Which one fits depends on your workflow. |
| **Missing** | 3 | Git Platform has no built-in equivalent. |

GitHub links point to official documentation. Local links describe the
implementation and the [eight firsthand requests](firstpick-feedback.md)
marked F1–F8. The [criticism ledger](research-evidence.md), [praise ledger](github-praise-research.md)
and [developer accounts](developer-perspectives.md) explain why these
tasks were selected. The counts give each row equal weight. They say
nothing about speed, reliability or how many people prefer either product.

[Discovery](#finding-and-returning-to-work) ·
[Hosting and collaboration](#hosting-access-and-collaboration) ·
[Review and merge](#reviewing-and-merging-changes) ·
[Distribution](#files-releases-and-packages) ·
[Automation and tools](#automation-integrations-and-developer-tools) ·
[Other gaps](#other-github-features-without-a-built-in-equivalent)

## Finding and returning to work

| Feature | Rating | GitHub | Git Platform and the practical difference |
| --- | --- | --- | --- |
| [Repositories and Stars filters](../personal-discovery.md#repository-and-star-queries) · [F1](firstpick-feedback.md#f1-finding-repositories-and-stars) | **Improved** | [Stars][stars] has search, sorting, filters and lists. [Repository search][repo] has qualifiers for language, stars, forks and push date. | Both lists use the same filters in the browser and CLI. Combine owner, role, visibility, fork status, language, minimum stars and recent changes across all pages. Remove one filter without rebuilding the search. |
| [Profile pins](../personal-discovery.md#public-pins) · [F2](firstpick-feedback.md#f2-choosing-what-to-pin) | **Improved** | [Six slots][pins] shared by repositories and gists. [Eligibility][pinrules] generally requires ownership or a contribution in the past year. Starring someone else's fork does not qualify. | Order **12 public repositories** you own or star, including other people's forks. No contribution required. There are no gist pins. Your first pin can make your profile and biography public. |
| [Landing page](../frontend.md#finding-a-repository) · [F3](firstpick-feedback.md#f3-opening-the-homepage) | **Improved** | The [dashboard][dash] brings together several activities and can include a Copilot prompt. | Sign-in opens Repositories, with no chat prompt. Feed and review agents have separate entry points. This addresses the [homepage placement complaint](research-evidence.md#3-r1q5tsux). |
| [Feed recommendations](../personal-discovery.md#feed) · [F4](firstpick-feedback.md#f4-discovering-projects-in-the-feed) | **Improved** | The [dashboard][dash] includes recommendations. Firstpick saw trending repositories and projects popular with followed users. | Each suggestion shows the languages it shares with your public projects. It excludes private work, your own projects and existing stars. No matching file extensions means no suggestions. |
| [Switch repository](../personal-discovery.md#switch-repository) · [F6](firstpick-feedback.md#f6-switching-repositories) | **Improved** | GitHub offers [navigation based on context and recent use][switch]. The order of the switcher in Firstpick's example was unclear. | See up to 15 repositories you belong to or have starred, ordered by last known change, with the reason and time. A push or discussion can move a project up. Opening it cannot. Search reaches older projects too. |
| [README placement](../personal-discovery.md#code) · [F7](firstpick-feedback.md#f7-reading-a-repository) | **Improved** | The [repository README][tree] appeared below the files in the observed Code view. | Read the README first or use **Jump to files**. Both views come from the same commit. This saves scrolling when deciding what a project does. |
| [README discovery and formatting](../personal-discovery.md#readme-and-root-files-at-one-revision) | **Partly** | GitHub recognizes [READMEs][tree] in `.github`, the root and `docs`. | Only the branch root is searched. Markdown previews support headings, paragraphs and fenced code. Links, images and HTML stay as text. |
| [Profiles and activity](../discovery.md#people-stars-and-discovery) | **Partly** | Profiles include a [contribution graph and timeline][profile]. | See a biography, visible repositories and contributions on this installation. Activity follows memberships and stars. There is no GitHub-wide contribution history. |
| [Code search](../discovery.md#search-across-repositories) | **Partly** | [Code search][code] supports regular expressions, path and repository qualifiers, and symbol definitions. | Literal, regex and symbol searches scan up to five repositories per page. Symbol matches use word boundaries and likely definitions. Results distinguish failed scans from zero matches. |

## Hosting, access and collaboration

| Feature | Rating | GitHub | Git Platform and the practical difference |
| --- | --- | --- | --- |
| [Running the host](../identity.md#operator-checklist) | **Different** | GitHub operates [GitHub.com][hosting]. GitHub Enterprise Server is a separate self-hosted product. | You operate one Linux installation, including its HTTPS proxy, users and backups. Public means anyone who can reach that installation. |
| [Public and private repositories](../identity.md#publication) | **Same** | Owners can [change repository visibility][visibility]. | Private is the default. Owners can choose Public at creation or later and restrict future reads again. Existing clones remain with their owners. |
| [Private work in a public project](../hybrid-guide.md) | **Different** | GitHub offers a [temporary private fork][advisoryfork] for invited collaborators working on a security advisory. | Hybrid supports separate spaces for ongoing work with named accounts and teams. Each has its own Git history, PRs and uploads. A rule can publish complete selected files from a mixed push while the original commit stays private. Each space needs its own checkout for Git work. |
| [Git transport](../../README.md#push-a-branch) | **Partly** | GitHub supports [HTTPS and SSH][git]. | Clone, fetch and push over Git smart HTTP. Use HTTPS for remote access. No SSH endpoint. |
| [Repository mirrors](../mirrors.md) | **Different** | [GitHub's guide](https://docs.github.com/en/repositories/creating-and-managing-repositories/duplicating-a-repository) uses a mirror clone, periodic fetch and mirror push. Git LFS needs separate steps. | Owners preview and schedule a one-way HTTPS pull or push from Settings or `gp`. Preserve stops on deletions and rewrites. Exact requires a new, empty destination. Only selected branches and optional tags transfer, with a 64 MiB pack limit. |
| [Renamed repositories](../discovery.md#names-and-independent-forks) | **Improved** | GitHub [redirects old names][rename], but reusing the original name ends the redirect. | The old name remains reserved permanently. Scripts and old Git remotes reach the same repository under its current permissions. That removes one source of [rename failures in scripts](research-evidence.md#30-gh11754). |
| [Forks](../../README.md#fork-or-rename-a-repository) | **Different** | A [fork of a public repository][fork] stays public in its network. | A public source produces a private, independent copy of branches and tags. The user can publish it later. No issue history or grants transfer, and the fork pack must fit within 64 MiB. |
| [Teams and roles](../identity.md#roles-and-teams) | **Partly** | [Organization roles][access] include read, triage, write, maintain and admin. | Owners grant reader or writer access directly or through teams. The strongest remaining grant wins. No separate triage or maintain role. |
| [Account recovery](../identity.md#accounts-and-recovery) | **Different** | GitHub documents several [account recovery methods][access2], including 2FA recovery codes. | A user can reset a password with a one-time code. If that code is lost, the local operator verifies identity and issues a replacement. |
| [Audit history](../../README.md#give-a-reviewer-access) | **Partly** | [Organization audit logs][audit] record actions across the organization. | Owners review events for their repositories. There is no organization-wide audit console. |
| [Access tokens](../identity.md#effective-permissions) | **Partly** | [Fine-grained tokens][auth] can target selected repositories and individual permissions. | Choose an account token or read/write access to one repository. Packages and workflow dispatch have their own credentials. |
| [Issue lifecycle](../collaboration.md#issues) | **Same** | [Issues][issuescore] support discussion and open or closed state. | Open, discuss, close and reopen issues from either client. |
| [Discussions](../community.md#discussions) | **Partly** | [GitHub Discussions][discussion] provides a forum outside issue and PR threads. | General, Ideas and Q&A support plain text, replies, moderation and accepted answers for questions. Categories are fixed. Public projects can opt in to posts and fork proposals from signed-in outsiders. |
| [Issue planning](../collaboration.md#issues) | **Partly** | [Sub-issues][issues], [dependencies][deps] and [labels][gissues] support planning and triage. | One parent, multiple blocking links and linked pull requests within a repository. No issue labels or milestones. A blocking link does not prevent closure. |
| [Project boards](../discovery.md#project-triage) | **Partly** | [Projects][projects] offers table, board and roadmap views. | Each repository has boards with four fixed columns. Moving a card to Done leaves its issue or pull request open. |
| [Notification inbox](../collaboration.md#inbox) | **Partly** | Users can [triage notifications][inbox], save items and manage subscriptions. | A personal inbox links to relevant conversations. Reading leaves an item in place until you mark it done. You can restore it, but there is no equivalent subscription manager. |

## Reviewing and merging changes

| Feature | Rating | GitHub | Git Platform and the practical difference |
| --- | --- | --- | --- |
| [Pull requests between branches](../../README.md#push-a-branch) | **Same** | [Propose and discuss a change][prcore] between two branches. | Select source and target branches in one repository, inspect the diff and discuss the proposal. |
| [Pull requests from forks](../community.md#proposing-a-change) | **Partly** | [A fork can propose a change upstream][pull]. | The owner of a direct fork can publish a specific commit and its full history to a Public upstream, including deleted files. The fork can stay private. Each update needs explicit publication. Required runner checks block merging because workflows cannot run on fork PRs. Hybrid upstreams refuse fork PRs. |
| [Line discussions](../collaboration.md#line-review) | **Same** | Reviewers can [comment on lines, reply and resolve conversations][comments]. | Anchor a thread to a side and line, reply and resolve it. The original excerpt and commit IDs remain available after a push. |
| [Review decisions](../landing.md#lifecycle-and-permissions) | **Different** | GitHub supports [approval and change requests][buttons]. Branch rules can [dismiss stale approvals][br]. | A writer other than the author can vote. Every decision applies to both exact tips and the current opening of the PR. Moving either branch requires fresh approval. |
| [Choice of review agent](../review-agents.md#choosing-a-route) · [F5](firstpick-feedback.md#f5-choosing-a-review-agent) | **Improved** | [Copilot reviews][review] run on GitHub. GitHub also offers [third-party coding agents][agents] for delegated tasks. | Choose an enabled OpenAI, Google or Anthropic API, then inspect the patch before sending it with your own key. You decide which advice to share. Direct requests can incur charges. |
| [Using a signed-in review tool](../../README.md#ask-a-review-agent) · [F5](firstpick-feedback.md#f5-choosing-a-review-agent) | **Partly** | GitHub can [request Copilot reviews automatically][agentprefs]. | The CLI prepares a prompt for Codex, Antigravity or Claude Code. You transfer it manually and check billing in that tool. Advice cannot approve a PR or satisfy a check. |
| [Branch protection](../landing.md#branch-rules) | **Partly** | [Protected branch rules][br] can match patterns, require reviews and checks, and restrict updates. | Require approvals, manual checks, runner results or a queue for an exact branch name. Protection also blocks the owner's direct pushes and deletions. |
| [Merge methods](../landing.md#landing-one-change) | **Partly** | [Merge commit, squash and rebase][merge] are available subject to repository settings. | Merge commit and squash are available. Rebasing requires local Git. The public side of a Hybrid project can merge only PRs created by a publication rule. |
| [Merge queue](../../README.md#run-the-queue) | **Partly** | GitHub can [test merge groups][queue] against the latest target and earlier changes in the queue. | An operator runs the queue one PR at a time. A moved target stops the stale attempt. A writer must check the new comparison and resubmit. |
| [Verifying a merge](../landing.md#restart-and-upgrade) | **Improved** | GitHub exposes [PR merge results][prrest] and [commit details][ghcommit]. | One attempt ID lets you verify the commit, tree, parents and current reachability after a lost response. Each squash has separate evidence. This addresses the [reported grouped-squash incident](developer-perspectives.md#website-review-and-switching). |

## Files, releases and packages

| Feature | Rating | GitHub | Git Platform and the practical difference |
| --- | --- | --- | --- |
| [Tags and Releases](../distribution.md#tags-and-published-source) · [F8](firstpick-feedback.md#f8-finding-tags-and-releases) | **Same** | [Tags and releases][tags] are separately browsable. A tag can exist without a release. | Both are direct repository destinations. A tag links to a release only when its name and Git object ID match the recorded source. |
| [Publishing releases](../distribution.md#releases-and-generic-packages) | **Partly** | GitHub supports [drafts, prereleases and generated release notes][releases]. | Publish notes against an existing tag, attach assets and see if the tag later moves or disappears. No draft or prerelease state. |
| [Discussion attachments](../distribution.md#discussion-files) | **Different** | [Files uploaded to public repositories][files] can be accessed anonymously. | Issue and PR attachments stay member-only even when the text is public. This protects the file but means a guest can miss context. |
| [Release downloads](../../README.md#share-a-build-or-a-discussion-file) | **Partly** | GitHub supports [binary assets on releases][assets]. | Downloads verify size and SHA-256. Each file is limited to 16 MiB. Attachments, assets and packages share a 1 GiB limit per repository. |
| [Packages](../distribution.md#package-credentials) | **Partly** | [GitHub Packages][packages] supports package managers and container registries. | Publish a generic file by name and version with a pinned source and scoped credentials. No npm, Maven or container registry protocol. |

## Automation, integrations and developer tools

| Feature | Rating | GitHub | Git Platform and the practical difference |
| --- | --- | --- | --- |
| [Workflow definitions](../runs.md#publishing-workflows) | **Partly** | [Actions workflows][runs] use YAML in the repository and can [reuse other workflows][work2]. | Owners publish versioned JSON definitions and can reuse pinned revisions. Existing Actions YAML and marketplace actions need rewriting. |
| [Run triggers](../runs.md#admission-and-observation) | **Partly** | [Events, schedules and manual requests][runs] can start jobs. | Manual and external requests target a revision. An operator schedules scans for branch changes, PRs and due jobs. Intermediate pushes can pass between scans. |
| [Runner environment](../runs.md#running-work) | **Partly** | GitHub supports hosted and [self-hosted runners][work]. | Execution starts disabled. The operator supplies a Linux sandbox with read-only source and no network. A job that downloads dependencies needs a different setup. |
| [Logs and diagnostics](../runs.md#results) | **Partly** | You can [view, search and download workflow logs][workflowlog]. | Members can search output and link to lines after cleanup and access checks. Only the first 256 KiB is kept for up to 30 days. |
| [Webhook events](../integrations.md#selecting-a-destination) | **Partly** | GitHub has an extensive [event catalog][deliver] and [signed payloads][githubapp]. | An operator approves receivers. Owners can subscribe to five event types covering issue and PR openings, verified merges, published releases and completed runs. Declared automated openings are excluded. |
| [Failed webhook delivery](../integrations.md#delivering-an-event) | **Different** | GitHub [requires manual or scripted redelivery][hooks] after a failure. | An enabled worker automatically retries transient failures up to three times with the same delivery ID. Receivers must handle duplicates. |
| [Automated submissions](../integrations.md#declaring-automated-contributions) | **Different** | [Interaction limits][mod] restrict which users can participate. | Owners can hold, allow or decline declared automated issues and PRs. Held items need a decision before publication. Moderation relies on disclosure and cannot detect undeclared automation. |
| [CLI account selection](../tooling.md#picking-an-account) | **Improved** | [`gh auth switch`][cli] changes the active account for a host. | Bind a named account to each working tree. The CLI verifies the expected user and host before repository requests. This addresses [work and personal account mix-ups](research-evidence.md#4-r1rnzzec). |
| [Clone from the terminal](../../cli/README.md#check-out-link-and-push-an-exact-commit) | **Same** | [`gh repo clone`][ghrepo] creates a local copy. | `gp repo clone` creates a local copy using the selected account or anonymous access for public projects. |
| [Check out a PR](../tooling.md#git-shortcuts) | **Different** | [`gh pr checkout`][checkout] can switch the current checkout to a PR branch. | `gp pr checkout` creates a separate detached checkout at the verified head. It leaves the current working tree untouched. |
| [Scripted API requests](../tooling.md#api-access-from-scripts) | **Partly** | [`gh api`][api] supports REST, GraphQL and pagination. GitHub publishes an [OpenAPI description][ghschema]. | `gp api` uses a versioned REST catalog, a limited set of writes and selected fields on repository, issue and PR lists. There is no GraphQL endpoint. |
| [Retry after a lost response](../collaboration.md#shared-rules) | **Different** | GitHub documents individual operations such as [creating an issue comment][replay]. Recovery depends on the operation. | For writes with receipts, reuse the same request ID and exact payload to recover the original result. Git pushes have separate verification and can remain unconfirmed. |

## Other GitHub features without a built-in equivalent

| Feature | Rating | What you would need outside Git Platform |
| --- | --- | --- |
| [GitHub Pages][pages] | **Missing** | Static site hosting and deployment. |
| [GitHub Codespaces][codespaces] | **Missing** | An interactive cloud development environment. The automation runner only executes jobs. |
| [Code scanning, secret scanning and Dependabot][security] | **Missing** | Separate analysis and dependency update tools. A required check can gate a merge, but it does not supply a scanner. |

[stars]: https://docs.github.com/en/get-started/exploring-projects-on-github/saving-repositories-with-stars
[repo]: https://docs.github.com/en/search-github/searching-on-github/searching-for-repositories
[pins]: https://docs.github.com/en/account-and-profile/how-tos/profile-customization/pinning-items-to-your-profile
[pinrules]: https://docs.github.com/en/account-and-profile/reference/profile-reference
[dash]: https://docs.github.com/en/account-and-profile/reference/personal-dashboard
[switch]: https://docs.github.com/en/get-started/accessibility/github-command-palette
[tree]: https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/about-readmes
[profile]: https://docs.github.com/en/account-and-profile/how-tos/contribution-settings/viewing-contributions-on-your-profile
[code]: https://docs.github.com/en/search-github/github-code-search/understanding-github-code-search-syntax
[hosting]: https://docs.github.com/en/get-started/onboarding/getting-started-with-github-enterprise-cloud
[visibility]: https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/managing-repository-settings/setting-repository-visibility
[advisoryfork]: https://docs.github.com/en/code-security/tutorials/fix-reported-vulnerabilities/collaborate-in-a-fork
[git]: https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/about-authentication-to-github
[rename]: https://docs.github.com/en/repositories/creating-and-managing-repositories/renaming-a-repository
[fork]: https://docs.github.com/en/pull-requests/reference/forks
[access]: https://docs.github.com/en/organizations/managing-user-access-to-your-organizations-repositories/managing-repository-roles/repository-roles-for-an-organization
[access2]: https://docs.github.com/en/authentication/securing-your-account-with-two-factor-authentication-2fa/recovering-your-account-if-you-lose-your-2fa-credentials
[audit]: https://docs.github.com/en/organizations/keeping-your-organization-secure/managing-security-settings-for-your-organization/reviewing-the-audit-log-for-your-organization
[auth]: https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens
[issuescore]: https://docs.github.com/en/issues/tracking-your-work-with-issues/administering-issues/closing-an-issue
[issues]: https://docs.github.com/en/issues/tracking-your-work-with-issues/using-issues/adding-sub-issues
[deps]: https://docs.github.com/en/issues/tracking-your-work-with-issues/using-issues/creating-issue-dependencies
[gissues]: https://docs.github.com/en/issues/using-labels-and-milestones-to-track-work/managing-labels
[projects]: https://docs.github.com/en/issues/planning-and-tracking-with-projects/customizing-views-in-your-project/changing-the-layout-of-a-view
[inbox]: https://docs.github.com/en/subscriptions-and-notifications/how-tos/viewing-and-triaging-notifications/managing-notifications-from-your-inbox
[prcore]: https://docs.github.com/en/pull-requests/get-started/about-pull-requests
[pull]: https://docs.github.com/en/pull-requests/how-tos/create-pull-requests/creating-a-pull-request-from-a-fork
[comments]: https://docs.github.com/en/pull-requests/how-tos/review-pull-requests/commenting-on-a-pull-request
[buttons]: https://docs.github.com/en/pull-requests/how-tos/review-pull-requests/reviewing-proposed-changes-in-a-pull-request
[br]: https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches
[review]: https://docs.github.com/en/copilot/how-tos/copilot-on-github/use-copilot-agents/copilot-code-review
[agents]: https://docs.github.com/en/copilot/concepts/agent-capabilities/about-agents/about-third-party-coding-agents
[agentprefs]: https://docs.github.com/en/copilot/how-tos/copilot-on-github/set-up-copilot/configure-code-review
[merge]: https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/about-merge-methods-on-github
[queue]: https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue
[prrest]: https://docs.github.com/en/rest/pulls/pulls
[ghcommit]: https://docs.github.com/en/rest/commits/commits
[tags]: https://docs.github.com/en/repositories/releasing-projects-on-github/viewing-your-repositorys-releases-and-tags
[releases]: https://docs.github.com/en/repositories/releasing-projects-on-github/managing-releases-in-a-repository
[files]: https://docs.github.com/en/get-started/writing-on-github/working-with-advanced-formatting/attaching-files
[assets]: https://docs.github.com/en/repositories/releasing-projects-on-github/about-releases
[packages]: https://docs.github.com/en/packages/learn-github-packages/introduction-to-github-packages
[runs]: https://docs.github.com/en/actions/concepts/workflows-and-actions/workflows
[work2]: https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows
[work]: https://docs.github.com/en/actions/reference/runners/self-hosted-runners
[workflowlog]: https://docs.github.com/en/actions/how-tos/monitor-workflows/use-workflow-run-logs
[deliver]: https://docs.github.com/en/webhooks/webhook-events-and-payloads
[githubapp]: https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries
[hooks]: https://docs.github.com/en/webhooks/using-webhooks/handling-failed-webhook-deliveries
[mod]: https://docs.github.com/en/rest/interactions/user
[cli]: https://cli.github.com/manual/gh_auth_switch
[ghrepo]: https://cli.github.com/manual/gh_repo_clone
[checkout]: https://cli.github.com/manual/gh_pr_checkout
[api]: https://cli.github.com/manual/gh_api
[ghschema]: https://docs.github.com/en/rest/about-the-rest-api/about-the-openapi-description-for-the-rest-api
[replay]: https://docs.github.com/en/rest/issues/comments
[discussion]: https://docs.github.com/en/discussions/collaborating-with-your-community-using-discussions/about-discussions
[pages]: https://docs.github.com/en/pages/getting-started-with-github-pages/what-is-github-pages
[codespaces]: https://docs.github.com/en/codespaces/about-codespaces/deep-dive
[security]: https://docs.github.com/en/code-security/getting-started/github-security-features
