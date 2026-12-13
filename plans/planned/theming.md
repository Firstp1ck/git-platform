# Personal and shared themes

Today the header switches between System, Light and Dark, but changing the
palette means rebuilding the site. A reviewer should be able to pick a
different palette for each mode, customize a copy while looking at a diff,
and see the saved result on another signed-in device.

Astra implements this plan on the themes and extensions task branch.
Sol reviews the integrated changes independently. Work from 52d05fa and
preserve the [existing appearance behavior](../../wiki/frontend.md#choose-a-theme).

## What belongs where

- Keep the header, mobile menu and sign-in controls. The device owns mode.
  Keep the existing storage key, pre-paint mode, cross-tab changes and
  blocked-storage fallback. System must follow live OS changes.
- The server owns the signed-in user's palette choices and personal library.
  Use one bounded document per account and an integer revision, with a unique
  user relation and additive migration. No row means installation defaults.
  Keep theme names and definitions out of public profiles, local storage
  and guest views. Clear account state at logout or identity change. Ignore
  late loads and notify other tabs to refetch after a save.
- GET and POST /api/v1/account/appearance use the existing unrestricted
  account boundary, CSRF and atomic write conventions. POST string fields
  request_id, version and settings (JSON). Validate the whole document,
  compare the revision inside the transaction and use existing receipts.
  A lost response can be retried with the same UUID. A stale edit keeps
  the draft and offers reload. Never let a replay replace newer client state.
- Operators may publish a small read-only catalog and default pair through
  an optional GIT_PLATFORM_THEMES file. Use a bounded, service-owned file
  outside the data and web roots, with stable IDs. Return public colors
  and names separately from private preferences. Never expose paths.
  Missing or invalid configuration, deleted IDs and older servers must
  leave a usable stock appearance. Distinguish explicit stock from follow
  default. An administrator changing the default preserves explicit choices.
  Guests use the public default. Apply the stock mode before first paint
  and load palettes without blocking navigation or caching private data.

## Build and verify in order

1. Convert remaining paired color literals into roles in style.css and
   spaces.css. Preserve the current Git Platform palette. Ship Graphite,
   Midnight, Forest, Warm Paper and High Contrast with both appearances.
   Preserve explicit +/- markers and private-space labels. Use separate
   roles for interactive colors, focus, warnings, destructive actions,
   code, additions, deletions and search matches.
2. Define a version 1 JSON palette with a name, appearance, canvas and
   accent in #RRGGBB, plus optional named color overrides and light/dark
   variants. Derive unspecified colors from safe defaults. Limit personal
   themes to 16, names to 64 characters and an import to 16 KiB. Use
   stable IDs distinct from names and separate built-in, shared and
   personal namespaces. Export portable colors without account identifiers.
   Import the compatible T3 Code color subset with a preview of ignored
   roles. Reject executable content, CSS, URLs, unknown native fields,
   invalid values and unsupported versions. Never apply raw style text.
   Use shared examples to check browser and server agreement.
3. Add the account API, catalog and an Appearance link from Account to
   /account/appearance. Keep sign-in return routing and previous clients
   working. Preserve saved selections when an installation theme disappears.
   Explain fallback and offer a replacement. Keep operator files separate
   from database backups. Document upgrade, configuration and rollback.
4. Put light and dark selections above a side-by-side editor and live
   sample. On phones stack them. Use the existing Space Grotesk headings,
   IBM Plex Sans controls and IBM Plex Mono diff. The stock sample uses
   mist #e8eff4 around white #ffffff surfaces, ink #172d40, violet
   #4734bb actions, green #006346 additions and red #a52844 deletions.
   Show a short repository change with a warning, focusable action and
   both diff signs. Keep edits in the preview until Save. Support create,
   duplicate, rename, edit, import, export, confirmed delete, cancel and
   reset selections without erasing the library. Deleting a selected theme
   resets its slot in the same save. Guard unsaved edits. Show field errors,
   pending writes and retry without losing the draft. Keep recovery controls
   readable even with a bad preview. Preserve focus and reduced motion.
5. Test stock parity, palette switching without losing a draft, keyboard,
   320px, zoom, blocked storage, system changes, account switching, import
   failures and round trips. Check rendered foreground/background pairs
   including diff and buttons for 4.5 to 1 normal text and 3 to 1 focus
   contrast. Correct unsafe derived colors or reject them before applying.
   Exercise a real save from one browser and read from another, duplicate
   and stale writes, lost responses, restricted credentials, catalog loss,
   existing database upgrade and operation against an older server.

Typography controls, density, custom CSS, background images and full
editor syntax-theme conversion are separate choices. They change layout
or require a different format from this palette contract.

## Completion

Run focused tests, scripts/check.sh and applicable restore checks through
the host launcher. Inspect desktop and phone captures. Resolve verified
Sol findings and record omissions before archiving.

## Account and palette contract

Use the [wire examples](../../wiki/fixtures/appearance.json) and
[portable roles](../../wiki/fixtures/appearance-contract.json) as test
inputs. Runtime assets must ship without the wiki. Anonymous GET
/api/v1/themes returns the catalog. For absent or invalid files return
the corresponding configuration state, stock defaults and an empty list.
The operator file contains light, dark and themes as in the example.
Use shared IDs with a lowercase slug of up to 48 letters, digits or
hyphens, starting with a letter. Personal IDs use lowercase UUIDs.
A slot accepts default, a built-in, a matching personal ID or a shared
ID. On every save the server checks that the selected palette covers
the slot's mode, including after a personal edit. An unchanged shared ID
that disappeared or lost that mode survives unrelated edits. Show the
stock fallback and saved ID. Reject new selections of unavailable variants.

A palette covers its declared appearance and any explicitly supplied
opposite variant. Use the declared canvas, accent and colors as the base
only for that appearance. Apply a variant over the corresponding mode's
defaults, with same-mode overrides last. Filter each selector accordingly.
Scope the sample to the mode being edited. Check explicit foreground and
background pairs on both client and server. Derive or correct remaining
pairs in the renderer before applying any imported, stored or shared
colors. This keeps the full CSS palette calculation in one place.

Fetch the catalog and signed-in document independently of global session
error handling. Show failures with retry on the editor. A missing route
on an old server leaves the rest of the app usable. Include the new route
in the sign-in return list. Clear account overrides before painting a
changed or unknown identity, abort superseded requests and match the GET
user to the active account. Use a separate optional git-platform-appearance
channel for invalidation only. Keep the initial revision with the draft
across refreshes. On 409 appearance_changed offer reload without overwriting
edits. POST acknowledges the committed version only. Refetch after success
or replay. Never infer current settings from that acknowledgement.

## Problems

The first design council used Sol for the implementation perspective.
Opus exhausted its Claude Code and Antigravity quotas. Astra and Sol
agreed with the initial design. Neon identified the edge cases specified
above. The council had two distinct inference providers.

The Sol backend review identified incomplete contrast checks on raised
surfaces and a leaked file descriptor when the shared catalog path was
a directory. Both failed before the fix. All 11 backend appearance tests
now pass. The shared fixture records the five additional color pairs for
the client and server. The native reviewer preset was unavailable, so
Sol ran directly with read-only instructions.

Sol's frontend review found that mixed T3 and native files could pass
validation, local sign-out could discard an edit, deletion could lose
keyboard focus and custom borders could make inputs disappear. Tests
reproduced all four problems and passed after the fixes. The updated
client passed 58 unit and 266 Chromium tests. The live exercise verified
an upgrade, a browser save, a second device, sign-out and a stale receipt
after restart. The T3 importer accepts six-digit hex values. Exports
containing OKLCH need conversion first. Context7 was out of quota.
The worker used installed types and executable checks.
