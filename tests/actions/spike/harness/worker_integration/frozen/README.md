# Frozen Worker integration inputs

Frozen on 14 December 2026 before any Worker integration harness code. A change to any file listed in `manifest.json` needs a new fixture revision and a new review. Harness code must never rewrite these files or replace an expectation with engine output.

| File | Contents |
| --- | --- |
| `cases.json` | The 12 starts in order, the job each compiles, the ordered launches the supervisor must observe, outcomes, effects, gateway decisions and verdicts |
| `trust-boundaries.md` | Supervisor, Worker and workload domains, the launch integration point and the evidence rules |
| `pins.json` | Worker distribution, source commit, parser, action pins and every reused harness file by SHA-256 |
| `budget.json` | Engineering days, start cap, ordering, stop rules, host and guest limits, deadlines and byte limits |
| `repos/` | Three new workflows for interrupt, missing launch and denied artifact |
| `events/` | Their synthetic dispatch payloads |
| `manifest.json` | SHA-256 of every file above |

The other cases reuse the frozen M0 repositories and events under `tests/actions/spike/` unchanged.
