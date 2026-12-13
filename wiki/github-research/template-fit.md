# When to use the shared template for Git hosting

Start `git-platform` as a web application that hosts Git repositories. Use
`TEMPLATE-TauriDjangoReactTailwind` as a reference and bring over individual
components as the platform needs them. Avoid forking the whole template.

The full template fits applications where a desktop installation starts its
own Django backend and manages a local or shared database. Replacing the
sample Items module still leaves employee accounts, printing, database setup
and desktop updates in the application. A Git host needs to serve repositories
even when every desktop client is closed.

## What to reuse and when

| Area | Recommendation |
| --- | --- |
| Web interface | Reuse React, TypeScript, Tailwind, form controls, themes and translations. Design repository navigation and diff views around reading and reviewing code. |
| Web and CLI API | Reuse the Django REST Framework and OpenAPI setup when defining the first endpoints. Give the website and CLI the same operations, errors and pagination. |
| Notifications and audit history | Adapt these when adding reviews and membership changes. Check repository access before showing private activity. |
| Background jobs | Consider the template's retry and job recovery logic when indexing repositories or delivering webhooks. Keep workers independent of desktop startup. |
| Desktop client | Revisit Tauri if a companion app needs local checkout access or native notifications. Have it use the hosted API. |

## Where the template stops fitting

**Repository access.** The template starts with an installation role and can
scope records by department. A contributor might maintain one repository,
have read access to a second and have no access to a third. Model permissions
per organization, team and repository. Apply the same rules to browser
sessions, CLI tokens and Git credentials.

For example, after a contributor loses their only grant to a private repository,
the next web request, API request and Git fetch should all deny access.
Hiding the repository in the sidebar alone would leave the other paths open.

**Git storage and transport.** Keep Git objects and refs in Git repositories.
Use the application database for metadata such as issues, reviews and
memberships. Evaluate an existing Git hosting service before implementing
clone, fetch and push over SSH and HTTPS. That choice remains open.

**Installation features.** Leave out desktop database switching, installer
updates, employee registration, PDF extraction and printing. None is needed
to host a repository or review a pull request.

The [criticism research](research-evidence.md) records problems with slow
diffs and missing API operations. The [praise research](github-praise-research.md)
highlights familiar review workflows and CLI automation. A useful first check
is whether someone can open a pull request, review the diff and submit a
comment through either the website or the CLI.
