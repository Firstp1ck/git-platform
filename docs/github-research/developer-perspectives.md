# What ten developer accounts add to the GitHub research

Collected 2026-12-12. The ten accounts include nine people and a podcast hosted by two of them.

The clearest recurring problem was a client telling someone that work was missing when it couldn't read it. An updater reported no releases, a PR viewer lost private attachments, and a preview hid why it failed. [Three projects documented the causes and fixes](#when-a-read-fails). A missing credential and an exhausted quota call for different next steps. Neither establishes that a repository is empty.

The cost of leaving depends on who uses the host. [Theo](https://rosetta.to/u/t3dotgg/whats-next) values being able to look up a contributor's history across projects. [ThePrimeagen](https://rosetta.to/u/theprimetimeagen/github-might-be-in-trouble) thought newcomers who work through agents might barely care where the code lives. He still expected to use GitHub himself.

## Website, review and switching

**1. One incident, several reactions.** On April 24, [@theo on X](https://x.com/theo/status/2047721472521621991) asked whether GitHub needed a competitor after a merge appeared to undo earlier work. In his [April 30 video](https://www.youtube.com/watch?v=R7ex-Gt8dtw) he distinguished that loss of trust from a slow PR tab and a diff redesign he thought was starting to improve. [Transcript](https://rosetta.to/u/t3dotgg/i-give-up).

[@ThePrimeagen's April 25 post](https://x.com/ThePrimeagen/status/2048033949864051173) was a joke. In his [April 28 video](https://www.youtube.com/watch?v=b13m-iuu4XU) he questioned how teams could tell what had landed and how GitHub measured the impact. His [explanation](https://rosetta.to/u/theprimetimeagen/github-are-you-joking) included speculation about the cause. A [Hacker News reply on April 29](https://news.ycombinator.com/item?id=47944757) describes an actual check. The author found the entire change missing when comparing a PR marked merged with the local tree.

[@NerdSnipePod's May 1 episode](https://podcasts.apple.com/us/podcast/we-need-to-talk-about-openai/id1892197141?i=1000765032521) gives GitHub reliability a [chapter at 42:34](https://www.youtube.com/watch?v=3FkZDT2HWsA&t=2554s) and links Theo's post. The chapter title establishes the show's framing. I couldn't verify a speaker-by-speaker transcript, so I haven't attributed a separate account of the incident to Ben Davis.

GitHub's [final incident report](https://www.githubstatus.com/incidents/zsg1lk7w13cf) narrowed its [early account](https://x.com/kdaigle/status/2047803291988590609). On April 23, multi-PR squash groups in the merge queue produced incorrect commits affecting 2,092 PRs. GitHub ruled out ordinary merges outside the queue and the queue's rebase and merge methods. It reverted the change. This is one resolved incident.

**2. What a replacement would cost.** On May 6, [Theo compared alternatives](https://www.youtube.com/watch?v=HuE7OvOckfE). From a PR he could open the author's profile, see other contributions and follow a package back to its issues and source. He encouraged trying alternatives but [expected that history to fragment](https://rosetta.to/u/t3dotgg/whats-next). Exploring other hosts doesn't establish that he migrated.

**3. Who needs a GitHub account?** On March 9, [ThePrimeagen](https://www.youtube.com/watch?v=f3u57jkwBFE) [argued](https://rosetta.to/u/theprimetimeagen/github-might-be-in-trouble) that creating an account and configuring a remote can be too much setup for someone who just wants an agent to save their work. This was a prediction about new users.

**4. Keeping a project forkable.** On April 8, [@badlogicgames, Mario Zechner](https://mariozechner.at/posts/2026-04-08-ive-sold-out/), pointed to GitHub's fork button as a way for the community to keep Pi going if it lost confidence in the new stewardship. He also wanted old repository links to survive the move.

**5. Keeping review manageable.** In [Pi's January 18 contribution guide](https://github.com/earendil-works/pi/blob/3eded2c146d7620ad65ce7a20c85767d3485dffd/CONTRIBUTING.md), Zechner asked newcomers to explain a change in an issue before submitting code. Generating plausible patches had become cheap, while checking them still took maintainer time. The [November 9 version](https://github.com/earendil-works/pi/blob/e370b44b578d3459194ba264c6aa5c1a904e9e74/CONTRIBUTING.md) also auto-closes first-time issues for maintainers to screen and reopen. These are Pi's rules.

**6. What reviewers look at.** In a [November 14 talk, starting at 9:40](https://www.youtube.com/watch?v=O_zcc6Xl12g&t=580s), @poteto, Lauren Tan, described moving repeated review comments into automated checks. Her team increasingly reviewed recordings, screenshots and verification results alongside changes. The [talk transcript](https://tube.wave.co/all-code-is-slop-except-mine-lauren-tan-spacexsi-O_zcc6Xl12g) describes a review practice. It gives no verdict on GitHub's diff viewer.

**7. Private hosting as a backup.** In an [October 31 guide on X](https://x.com/poteto/status/2116576229319233596), Tan suggested keeping bot skills in a private GitHub repository so they could be preserved independently of the bot.

## When a read fails

These are project reports from the named accounts. Several PRs disclose AI assistance. They document what the projects changed and carry less weight as evidence of personal sentiment.

| Origin and date | What the user saw | What the project changed |
|---|---|---|
| 8. @davis7, Ben Davis, [tx9 #17](https://github.com/davis7dotsh/tx9/pull/17), July 9 | The updater said no releases existed despite two published versions. It had interpreted an anonymous 404 on a private repository as an empty list. | The updater switched to the public release site already used by the installer. |
| 9. @maria_rcks, [T3 Code #11706](https://github.com/pingdotgg/t3code/pull/11706), September 14 | A PR could load while its private images and videos returned 404 because the browser lacked the repository credential. | The client used the server's authenticated access to stream the media. Maria's [August 10 announcement](https://x.com/maria_rcks/status/2086893561832673395) shows the PR tabs in question. |
| 10. @steipete, Peter Steinberger, [OpenClaw #136841](https://github.com/openclaw/openclaw/issues/136841), September 3 | A generic preview failure hid whether a credential was missing or the API quota had run out. | The [follow-up](https://github.com/openclaw/openclaw/issues/136841#issuecomment-5520938998) records the fix. A [September 19 change](https://github.com/openclaw/openclaw/pull/153181) kept cached details visible with a warning and a link to the original. |

## APIs and the gh CLI

**11. Loading a PR can cost too many requests.** Maria's [Pi extension](https://github.com/maria-rcks/pi-github) uses `gh api` to gather threads, diffs and images. In a separate client, [T3 Code #9176, September 2](https://github.com/pingdotgg/t3code/pull/9176), polling repeatedly fetched full details and launched bursts of `gh` processes. Reusing reads and deferring diffs cut a cold page load from 11 host reads to 5 in the project's synthetic test. That measures this client.

**12. A cache has limits.** The [October snapshot of Steinberger's workflow](https://github.com/steipete/agent-scripts/blob/bf4d15ab265aa6a4d844701f377ee7b1a6d68ca7/skills/github-cache-hygiene/SKILL.md) starts searches in a local archive, then uses `gh` for current metadata. An archived PR can already have closed or merged. This is a documented preference for when to use the CLI.

**13. Signing in and pushing are separate checks.** In [@dhh's Omarchy #20152, November 25](https://github.com/omacom/omarchy/pull/20152), a package change left Git pointing to a removed `gh` executable. HTTPS pushes failed until the migration configured the helper again. [November 29's sign-in change](https://github.com/omacom/omarchy/pull/20768) also replaced several prompts with a prefilled page. Both descriptions disclose Claude Code generation. They establish Omarchy's choices. I found no direct statement of DHH's overall view of GitHub.

**14. A dependency belongs in the tracker.** [@mattpocockuk, Matt Pocock, August 24](https://www.aihero.dev/skills-to-tickets) documented why his ticket workflow uses GitHub's native issue relationships through `gh`. A user [had to add a blocking link manually](https://github.com/mattpocock/skills/issues/513) after the agent wrote it only in prose. Another [found child tickets at the top level](https://github.com/mattpocock/skills/issues/554). Pocock describes fixes to the workflow. Both reports concern the same integration.

## Coverage and limits

I checked all ten public X profiles and followed available posts, replies and links to GitHub, YouTube, Apple Podcasts, Hacker News and the authors' sites. Public X timelines were partial and search was incomplete. I used transcripts for the spoken passages, excluded video summaries as evidence and kept promotional material separate. On his [sponsor page](https://www.davis7.sh/en/sponsors), Davis describes GitHub Actions as too slow for him and recommends Depot. That endorsement provides no independent performance comparison.

The 14 numbered groups cover January 18 through November 29, 2026. I counted each discussion, incident or documented practice once, including its follow-ups. They include project records and predictions, so they don't represent 14 independent user complaints. The sample overrepresents developers building coding agents. I kept it separate from the [criticism](research-evidence.md) and [praise](github-praise-research.md) counts.

Confidence is 93/100 for the attributed observations and project changes. The linked records support the specific examples. Partial timelines, overlapping hosts and AI-written PR descriptions limit what they establish about personal preferences or how often other developers run into the same problems.
