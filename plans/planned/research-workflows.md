# Research workflows

Start at 337c733 on the local hosting branch. The [gap inventory](../../docs/research-gaps.md)
maps baseline behavior to the research. Collect the independently proposed
architecture and frontend flows, reconcile the shared contract and have
Astra, Neon and Opus assess it before implementation.

Astra workers own backend, CLI and frontend in separate checkouts.
Integrate in that order on feat/research-workflows. The parent owns docs,
scripts and cross-client checks. Verify upgrade from the first release,
fresh setup, browser and CLI behavior against real Git and SQLite, loss of
access, and recovery after a lost response. Two Sol reviewers check the
integrated implementation, then verify accepted fixes.

## Problems

None recorded yet.
