# Repository mirrors

When a maintainer wants a second Git server to follow a project, the current
host offers a manual transfer. The owner should be able to choose the source,
review the destination and history involved, start a sync, and see why an
update stopped. A mirror must preserve unrelated work and the separation
between Hybrid public history and private spaces.

Work starts on `feat/repository-mirrors` from `3635c5a`. No real remote
will be changed during development. Test with disposable Git servers and
synthetic accounts. Use the existing platform conventions for permissions,
write receipts, operator commands and older clients.

## What other hosts do

[Forgejo's mirror guide](https://forgejo.org/docs/latest/user/repo-mirror/)
covers native incoming and outgoing replication. A pull mirror starts during
migration into a new repository. Push mirrors attach to an existing project,
can filter branches and can sync after a push. Both directions support a
timer and **Synchronize Now**. The guide warns that outgoing updates can
overwrite work. It also describes HTTPS tokens and SSH deploy keys for pushes.

[GitHub's duplication guide](https://docs.github.com/en/repositories/creating-and-managing-repositories/duplicating-a-repository)
describes a separate mirror clone, periodic fetch with pruning and a mirror
push. It handles LFS objects in a separate step. [GitHub Importer](https://docs.github.com/en/migrations/importing-source-code/using-github-importer/about-github-importer)
can bring over source and commit history once. Issues and pull requests stay
on the original host.

Use Forgejo's settings and sync controls as the starting point. Show which
server owns each direction. Git Platform advertises some fork proposal refs
and stores merge evidence. A blanket mirror of every ref would copy more
than a maintainer selected. Limit transfer to selected branch and tag history.
Keep private spaces, platform records and Git LFS payloads outside this scope.

## Delivery and proof

1. Review the contract with the design council against the existing Git
   transport, repository modes, authorization, discovery and recovery.
   Resolve material issues before starting isolated implementations.
2. Freeze the same wire examples and behavior for the backend, CLI and web
   workers. Each owns only its directory. The integration owner maintains
   this plan, shared fixtures, cross-client tests, docs and the comparison.
3. Inspect worker changes and integrate clients then backend on this branch.
   Verify owner setup, manual and scheduled operation, conflicts and recovery
   across the live clients. Compare exact branch and tag IDs on both sides and
   verify independent work and private objects stay out. Test older clients,
   upgrade and restore with disposable data.
4. Get independent implementation review, verify accepted fixes, record the
   checks and remaining limits, then archive this plan after verification.

## Problems

None recorded yet.
