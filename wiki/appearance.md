# Personal and shared themes

Use the monitor, sun or moon in the header to follow the system or stay in
light or dark mode. This setting belongs to the browser. It also works
before sign-in. Without browser storage it lasts until the next reload.

Open **Account → Appearance** to choose which palette goes with each mode.
Save your choices to use them the next time you sign in on another device.
The site starts with its built-in colors while it loads your preferences.
Signing out clears personal colors from the page.

For example, keep Warm Paper for daylight and choose Midnight for dark
mode. If the header is set to System, changing the device appearance
switches between them. Pick the installation default in either slot to
follow the operator's choice. An explicit choice of Git Platform keeps
the original violet palette even if the operator changes the default.

## Make a personal theme

1. In **Theme library**, select a palette and choose **Duplicate** to
   start from its colors. **Create** starts a new palette. Use HTTPS or
   a loopback address so the browser can generate a personal ID.
2. Give it a name and adjust the colors. Use the sample diff to check
   additions, deletions and focus. Follow any contrast warnings before
   saving. The rest of the page keeps its saved colors while you edit.
3. Check the **Light theme** and **Dark theme** selections. A theme only
   appears in the modes it supports. Choose **Save appearance** to save
   both selections and the library together. **Cancel** discards the draft.

**Reset selections** follows the installation defaults and keeps your
library. **Delete theme** asks for confirmation and resets any selection
using that theme. Save to apply either change.

Use **Export** to share the palette as JSON without your account ID.
**Import** also accepts compatible T3 Code version 1 files. The importer
keeps matching color roles and lists skipped roles, such as toolbar and
terminal colors. It drops collection and management metadata. Use opaque
`#RRGGBB` values even for skipped colors. If a T3 export contains
`oklch(...)` values, convert them to six-digit hex before importing.
T3 files put the canvas and accent inside `colors`, as in this example.

```json
{
  "version": 1,
  "id": "paper-light",
  "name": "Paper light",
  "appearance": "light",
  "colors": {
    "canvas": "#fcfcfc",
    "accent": "#1b4ed8",
    "text": "#27272a",
    "sidebar": "#fafafa"
  }
}
```

Here the importer keeps the canvas, accent and text. It lists
`sidebar` as ignored. Check the sample before saving.

If another tab saved first, your draft stays open. Export any palette
you want to keep before reloading the saved version.

## Publish a shared theme

Anyone who can reach the site can read the shared names and colors.
Keep private information out of this file. The following example publishes
a dark palette and keeps the original light colors.

```json
{
  "light": "builtin:stock",
  "dark": "shared:harbor",
  "themes": [
    {
      "id": "shared:harbor",
      "palette": {
        "version": 1,
        "name": "Harbor",
        "appearance": "dark",
        "canvas": "#101E28",
        "accent": "#88C0D0"
      }
    }
  ]
}
```

1. Save the JSON as a regular file owned by the service account with mode
   `0600`. Use an absolute path outside the data directory and web root.
   Keep the file at or below 64 KiB. Use a dedicated directory without
   symlinks and replace the file atomically when updating it.
2. Set `GIT_PLATFORM_THEMES` on the web service to that path and restart
   the service. With [Compose](deployment.md#optional-integrations-in-compose),
   mount the directory read-only and set the path inside the container.
   Workers do not need the file.
3. Open `/api/v1/themes` on the server. Check that `configuration` is
   `ready` and both defaults are correct. Reload the page to pick up
   later file changes. An unset path returns `absent`. An unreadable
   or invalid file returns `invalid`. Both use the stock defaults and
   an empty shared library. Check the path, ownership, mode and JSON.

Keep IDs stable across updates. After `shared:`, use up to 48 lowercase
ASCII letters, digits or hyphens, starting with a letter. A removed theme
or missing variant falls back to stock. Users retain their selection if
the ID and variant return. A change to another setting preserves it.

## Palette format

Use the [examples](fixtures/appearance.json) and
[role and built-in names](fixtures/appearance-contract.json). A palette
has version 1, a printable name of up to 64 characters, an appearance
of light or dark, a canvas and an accent. Colors use six hex digits
after `#`. An optional `colors` object overrides individual roles. An
optional `variants` object can supply light or dark overrides. A palette
covers its declared mode and any mode included in variants. The opposite
variant starts with that mode's defaults. Keep text readable against
its background and focus indicators distinct. CSS, external resources
and arbitrary style rules are outside the format.

A personal library and a shared catalog can each hold 16 palettes. Keep
each import within 16 KiB. The catalog defaults must refer to built-ins
or shared palettes that support the selected mode.

## Account API and recovery

GET `/api/v1/account/appearance` returns the current user, integer version
and settings. New accounts start at version zero with both slots set to
`default`. Personal IDs use `personal:` followed by a lowercase UUID.
A session or unrestricted account credential can access its own settings.
Repository credentials cannot read or change them.

POST to the same address with a UUID `request_id`, the original decimal
`version` as a string and the entire `settings` object encoded as a JSON
string. Keep the original request if the response is lost. Retrying it
returns the committed version. Read the account again for the current
values. On `409 appearance_changed`, compare your draft with the saved
choices before retrying with a new version and request ID.

Back up the installation before upgrading. Apply migrations before
starting the new server. Migration 0016 adds an account table and
leaves existing accounts on installation defaults. Back up the operator
file separately. After a save, reversing the migration would discard
preferences or receipts, so the server refuses it. Use the
[offline restore procedure](../TECHNICAL.md#restore-an-offline-copy)
with the matching earlier application and backup to roll back.
