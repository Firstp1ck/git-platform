# Notices for the M0 fixtures

## GitHub Docs example

`repos/shared-matrix/.github/workflows/shared-matrix.yml` comes from GitHub Docs, "Running variations of jobs in a workflow", section "Using an output to define two matrices", © GitHub, Inc.

- Source: <https://github.com/github/docs/blob/9fb65586695730468eb620cc391d312f00094793/content/actions/how-tos/write-workflows/choose-what-workflows-do/run-job-variations.md>
- License: [Creative Commons Attribution 4.0 International](https://creativecommons.org/licenses/by/4.0/). The github/docs README places documentation in `assets`, `content` and `data` under CC BY 4.0 and other code under MIT. The license file at that commit has SHA-256 `12d3a82a7d1378e6f597ec23d63a081aeb6ec4bc8de2a76ee9dc96c34c6d7a1b`.
- Changes: the Liquid template was rendered for Free, Pro & Team. `{% raw %}` and `{% endraw %}` were removed, and the two artifact reusables were resolved to `actions/upload-artifact@v4` and `actions/download-artifact@v5`. No other bytes changed.

## Pinned GitHub actions

`actions/checkout`, `actions/upload-artifact`, `actions/download-artifact` and `actions/cache` are MIT licensed, "Copyright (c) 2018 GitHub, Inc. and contributors". This directory contains none of their code. The compatibility manifest pins each by commit and tree, and the bundles are fetched from upstream when needed. Anyone who later redistributes those bundles has to ship the MIT notice with them.

## Original fixtures

Everything else in `tests/actions/spike/` and `tests/actions/compatibility/` was written for Git Platform and falls under the repository's [MIT license](../../../LICENSE).
