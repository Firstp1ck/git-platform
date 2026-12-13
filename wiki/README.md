# Git Platform wiki

If you're joining a team, [sign in to its server](../README.md#sign-in).
If you're hosting Git Platform yourself, start with
[installation on Linux](deployment.md). Both paths lead to the same
[first repository and push](../README.md#create-a-repository).

## Work on a project

| I want to… | Start here |
| --- | --- |
| Find a repository or return to a file | [Repositories, Stars and Feed](../TECHNICAL.md#find-and-follow-work) |
| Use Git from the terminal | [Set up gp](../cli/README.md) and [choose an account](../cli/README.md#pick-an-account) |
| Track a fix from an issue to a line of code | [Issues and line discussions](../TECHNICAL.md#trace-a-change-from-an-issue-to-a-line) |
| Ask a question or propose a fix without push access | [Discussions and pull requests from forks](../README.md#invite-questions-and-fixes) |
| Review a change before merging | [Review and merge a pull request](../README.md#review-and-merge-a-pull-request) |
| Share a file or branch with a smaller group | [Private spaces in a Hybrid repository](hybrid-guide.md) |
| Publish a build or attach a file | [Releases, packages and attachments](../README.md#share-a-build-or-a-discussion-file) |

## Run a server

The [operator guide](../TECHNICAL.md) covers accounts, access, workers
and recovery. Set up [HTTPS](identity.md#operator-checklist) before
anyone signs in from another machine.

- [Schedule repository jobs](deployment.md#repository-timers) or
  [run checks on a branch or pull request](../TECHNICAL.md#run-checks-on-a-branch-or-pull-request).
- [Mirror a repository](mirrors.md) or [send events to a receiver](../TECHNICAL.md#send-events-to-an-approved-receiver).
- [Back up the installation](../TECHNICAL.md#back-up-the-installation)
  and [restore a copy offline](../TECHNICAL.md#restore-an-offline-copy).

## Develop or integrate with Git Platform

Start with the [development guide](../DEVELOPMENT.md) for setup and tests.
For scripts, [query the API catalog](tooling.md#api-access-from-scripts)
to see which operations the server supports.

| Area | Reference |
| --- | --- |
| Hosting | [Architecture](architecture.md), [repository API](contract.md), [identity and permissions](identity.md), [web navigation](frontend.md), [themes](appearance.md) |
| Discovery | [Search, forks and boards](discovery.md), [personal lists, pins and Feed](personal-discovery.md) |
| Collaboration | [Issues, threads and inbox](collaboration.md), [community contributions](community.md), [merge rules and recovery](landing.md) |
| Storage | [Hybrid storage and publication](private-spaces.md), [space API](space-api.md), [files and releases](distribution.md) |
| Automation | [Execution model](automation.md), [workflow runs](runs.md), [events and declared contributions](integrations.md), [operator-managed extensions](extensions.md), [review agents](review-agents.md) |
| Verification | [API examples](fixtures/), [performance measurements](performance.md) |

## Research

The [GitHub comparison](github-research/feature-comparison.md) covers
individual workflows. The [research archive](github-research/README.md)
and [development baseline](research-gaps.md) explain why those workflows
were chosen and what changed during development.
