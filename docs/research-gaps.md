# What the GitHub research asks of this host

The baseline at `337c733` hosts private repositories on one Linux machine.
Members can browse branches, push or fetch according to role, open pull
requests and discuss a pair of commits from the web or CLI. A reviewer
who wants to point to one changed line has to type the reference by hand.

Evidence keys refer to the [criticism ledger](github-research/research-evidence.md)
(C1–C33), [praise ledger](github-research/github-praise-research.md)
(S01–S23) and [developer examples](github-research/developer-perspectives.md)
(D1–D14). The charts and structured data repeat evidence from these ledgers.
One example can inform multiple decisions. Historical reports describe
failure cases to test. Counts cannot rank feature demand.

## Implementation progress

The host now supports [issues, inline reviews and a personal inbox](collaboration.md),
[public reads, teams, recovery and scoped credentials](identity.md),
[discovery, forks, project boards and code search](discovery.md),
[review decisions, branch protection and verified merges](landing.md),
[attachments, tags, releases and packages](distribution.md),
[versioned workflows, isolated runs and required PR checks](runs.md),
[signed events and declared contributions](integrations.md),
[optional review agents](review-agents.md) and
[developer tooling](tooling.md) for named accounts, Git transfers
and API scripts. The web client and CLI use the same repository
permissions and revision checks.

The web client and CLI also support [personal discovery](personal-discovery.md).
They search the full repository and star lists, manage 12 ordered public
pins, explain Feed suggestions and show recent changes. The browser opens
on Repositories and places the README above the files.
[Discussions and pull requests from forks](community.md) let people ask
questions or propose a specific revision without upstream write access.
Owners of public projects can enable outside participation in Settings.

The table below keeps the original baseline so completed work can be
checked against the requests that motivated it.

## Firstpick’s additional requests

[Firsthand feedback F1–F8](github-research/firstpick-feedback.md) expands
the original inventory. The last column records the design choices.

| Area | Requested change | Decision |
| --- | --- | --- |
| Repository lists and profiles (F1, F2) | Narrow down Repositories and Stars. Feature more than six projects, including other people's work. | Filter the full collection by name, owner, role, visibility, fork status, language, stars and recent changes. Allow 12 ordered public pins from owned or starred projects, including forks. |
| Home and Feed (F3, F4) | Open on repositories and recommend projects based on the user's own work. | Keep Feed separate. Show the languages each suggestion shares with the user's public projects. Exclude private projects, existing stars and the user's own projects from suggestions. |
| Review agents (F5) | Offer API access and subscription access through Antigravity, Codex and Claude Code. | The CLI can contact three APIs directly. For a subscription, it prepares a prompt that the reviewer takes to their signed-in tool. The reviewer checks the account and billing plan there. |
| Repository navigation (F6, F7) | Switch between the 15 most recently changed projects. Show the README first. | Count changed branches and tags, verified merges, releases, new issues and pull requests, comments, threads and replies. Search beyond the first 15. Read the README and tree from the same commit. |
| Distribution (F8) | Give Tags and Releases independent navigation. | Implemented. A tag links to a release only when both the name and raw Git object ID match. |

## Product gaps at the start

| Workflow | Available at the baseline | Missing behavior | Evidence |
| --- | --- | --- | --- |
| Plan a change | Pull requests with descriptions | Open, discuss, close and reopen issues. Record parent and blocking relationships, link PRs, triage submissions and organize work in projects. | D5, D14, S02, S07, S18 |
| Review a line | Unified patch per file, comments tagged with both tips | Anchor threads to a side and line, reply and resolve from either client. Preserve the old context when code moves and navigate to current code. | C1, C5, C18, C24, C27, C28, S09, S20, D11 |
| Find code | Branch and path browsing | Refine a query, jump to a matching line, detect moved tips and disclose incomplete results. Broader discovery includes regex, symbols, multi-repository search and fork ranking. | C12, C15, C31, C32, S05, S16, S17 |
| Return to work | Repository and pull request lists | A personal inbox with durable done state, direct links and permission checks. Keep a task list distinct from a general activity feed. | C2, C28, D12 |
| Decide and land a change | Merge manually with Git | Approvals, requests for changes, close and reopen, verified server-side merge with evidence of what landed. Queue and squash need separate integrity checks. | D1, D6, C33, S13 |
| Show verification | Plain text comments | Private screenshots, recordings and release assets with authenticated downloads. Checks, job status and searchable logs tied to commits. | C7, C16, C29, D6, D8, D9, S11, S13 |
| Work from a terminal | Token environment variable, explicit repository IDs, JSON output | Select account per checkout, diagnose Git credentials separately from API login, PR checkout, clone and browse shortcuts, push-to-PR links, consistent handling of renamed remotes. | C4, C6, C8, C30, D3, D13, S03, S04, S06, S08, S14, S20, S21 |
| Integrate a tool | Documented REST shapes, bounded lists, selected patch reads | Page large collections, request selected data, offer a general API command and machine-readable schema. Give precise retry and limit guidance. | C9, C10, C11, C12, D10, D11, S03, S10, S11, S12, S15 |
| Control access | Local users, repository roles, revocable account tokens | Repository-scoped credentials, teams, audit history, self-service access and recovery. Package credentials become relevant with a registry. | C8, C16, C17, C25, C26, S02, S06 |
| Follow a project | Private repository links and clones | Fork with provenance, preserve links on moves, follow contributors across authorized projects, find projects and stars, trace packages and releases to source. Public discovery needs a visibility model. | D2, D4, D7, D8, S01, S02, S13, S18, S21, S22, S23 |
| Run automation | Scripts call the CLI and API | Event delivery, schedules, external triggers, reusable workflows, isolated runners and a policy for automated contributions. | C8, C19, C22, C23, C29, D5, D6, S02, S04, S09, S19 |

## What to preserve and measure

- C1, C13, C20, C21 and C24 concern speed, navigation and browser regressions.
  Check stable reading position, keyboard access and stale responses. Chromium
  alone cannot establish performance in Firefox or Safari.
- C13, C14, C33 and D7–D12 motivate recoverable submissions, tested backups,
  fewer requests and explicit errors. A failed private read must never look
  like an empty repository, missing release or zero matches.
- C2, C3, C22 and C23 favor user control over feeds and automated reviews.
  F3 and F5 distinguish a prominent homepage chatbot from a review agent
  the user explicitly chooses to run.
- C19, C25 and C26 also concern pricing, account suspension and support.
  A local installation can offer recovery procedures. It cannot demonstrate
  another service's pricing, uptime or support response. Likewise the network
  effects behind S01 and S23 cannot be delivered by a feature switch.

The [template assessment](github-research/template-fit.md) still applies.
Git owns objects and refs. SQL owns collaboration data. Every new surface
must honor current repository access, including indirect links and retries.
