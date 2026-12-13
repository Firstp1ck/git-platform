import { useLayoutEffect, useRef, useState } from "react";
import { Link } from "react-router";
import { Copy, Download, Moon, Plus, Sun, Upload } from "lucide-react";
import { useWrite } from "./api";
import { LeaveGuard, Loading, Problem } from "./ui";
import { appearancePath, type AppearanceState } from "./appearance-state";
import { PaletteFields, Sample } from "./appearance-fields";
import {
  acknowledgement,
  builtins,
  covers,
  limits,
  modes,
  paletteError,
  resolveTheme,
  validName,
  type Appearance,
  type Mode,
  type Palette,
  type Settings,
  type Theme,
} from "./palette";
import { importPalette } from "./palette-import";
import { defaults } from "./palette-render";

export function AppearancePage({ state }: { state: AppearanceState }) {
  const { shared, account, error, refresh } = state;
  return (
    <div className="appearance">
      <div className="heading">
        <h1>Appearance</h1>
        <Link to="/account">Account</Link>
      </div>
      {shared.error && (
        <Problem error={shared.error} retry={shared.retry}>
          Could not load shared themes.
        </Problem>
      )}
      {shared.data?.configuration === "invalid" && (
        <div className="notice row" role="alert">
          Shared themes are unavailable. Using Git Platform for installation defaults.
          <button onClick={shared.retry}>Retry</button>
        </div>
      )}
      {error && (
        <Problem error={error} retry={refresh}>
          {error.status === 404
            ? "This server does not support account themes."
            : "Could not load your appearance."}
        </Problem>
      )}
      {account ? (
        <Editor state={state} saved={account} />
      ) : (
        !error && <Loading>Loading appearance</Loading>
      )}
    </div>
  );
}

function options(groups: [string, Theme[]][], mode?: Mode) {
  return groups.map(([name, themes]) => {
    const choices = themes.filter((t) => !mode || covers(t.palette, mode));
    return (
      choices.length > 0 && (
        <optgroup label={name} key={name}>
          {choices.map(({ id, palette }, i) => (
            <option key={id} value={id}>
              {palette.name.trim() || "Untitled"}
              {choices.some((t) => t.id !== id && t.palette.name === palette.name)
                ? " (" + (i + 1) + ")"
                : ""}
            </option>
          ))}
        </optgroup>
      )
    );
  });
}

function Editor({ state, saved }: { state: AppearanceState; saved: Appearance }) {
  const { library, refresh, committed, setGuardSignOut } = state;
  const [draft, setDraft] = useState<Appearance>();
  const [preview, setPreview] = useState<{ id: string; mode: Mode }>();
  const [deleting, setDeleting] = useState<string>();
  const [reading, setReading] = useState(false);
  const [importError, setImportError] = useState("");
  const [ignored, setIgnored] = useState<string[]>([]);
  const [ack, setAck] = useState<number>();
  const save = useWrite(appearancePath, acknowledgement, true);
  const file = useRef<HTMLInputElement>(null);
  const name = useRef<HTMLInputElement>(null);
  const picker = useRef<HTMLSelectElement>(null);
  const deleteButton = useRef<HTMLButtonElement>(null);
  const current = draft ?? saved;
  const { settings } = current;
  const groups: [string, Theme[]][] = [
    ["Built-in", builtins],
    ["Shared", library.themes],
    ["Personal", settings.themes],
  ];
  const themes = groups.flatMap(([, themes]) => themes);
  const mode = preview?.mode ?? state.mode;
  const theme =
    themes.find((t) => t.id === preview?.id && covers(t.palette, mode)) ??
    resolveTheme(library, settings, mode).theme;
  const { id, palette } = theme;
  const personal = id.startsWith("personal:");
  const full = settings.themes.length >= limits.themes;
  const waiting = ack !== undefined && !!draft;
  const dirty = !!draft && !waiting && JSON.stringify(settings) !== JSON.stringify(saved.settings);
  const guard = dirty || save.locked;
  useLayoutEffect(() => {
    setGuardSignOut(guard);
    return () => setGuardSignOut(false);
  }, [guard, setGuardSignOut]);
  useLayoutEffect(() => {
    if (ack !== undefined && !state.loading && !state.error && saved.version >= ack)
      setDraft(undefined);
  }, [ack, state.loading, state.error, saved.version]);
  const conflict = save.error?.status === 409 && save.error.code === "appearance_changed";
  const stale = !!draft && !waiting && saved.version !== draft.version;
  const locked = save.locked || reading || waiting;
  const invalid = settings.themes.find(
    (t) => !validName(t.palette.name) || paletteError(t.palette),
  );
  const unavailable = modes.some(
    (m) =>
      settings[m] !== "default" &&
      settings[m] !== saved.settings[m] &&
      resolveTheme(library, settings, m).missing,
  );
  function select(theme: Theme, mode: Mode) {
    setPreview({
      id: theme.id,
      mode: covers(theme.palette, mode) ? mode : theme.palette.appearance,
    });
    setDeleting(undefined);
    setIgnored([]);
    setImportError("");
  }
  function update(next: Settings) {
    setDraft(
      JSON.stringify(next) === JSON.stringify(saved.settings)
        ? undefined
        : { ...current, settings: next },
    );
    setAck(undefined);
    if (!conflict) save.clearError();
    setDeleting(undefined);
  }
  function choose(mode: Mode, value: string) {
    const next = { ...settings, [mode]: value };
    update(next);
    select(resolveTheme(library, next, mode).theme, mode);
  }
  function edit(palette: Palette) {
    update({
      ...settings,
      themes: settings.themes.map((t) => (t.id === id ? { id, palette } : t)),
    });
    setPreview({ id, mode });
  }
  function add(palette: Palette, ignored: string[] = []) {
    if (full) return;
    if (!crypto.randomUUID)
      return setImportError("Open this site over HTTPS or on loopback to create a theme.");
    const item = { id: "personal:" + crypto.randomUUID(), palette };
    update({ ...settings, themes: [...settings.themes, item] });
    select(item, mode);
    setIgnored(ignored);
    requestAnimationFrame(() => name.current?.select());
  }
  async function read(file: File) {
    setReading(true);
    setImportError("");
    try {
      if (file.size > limits.paletteBytes) throw new Error("Choose a file up to 16 KiB.");
      const result = importPalette(await file.text());
      add(result.palette, result.ignored);
    } catch (error) {
      setImportError(error instanceof Error ? error.message : "Could not read this file.");
    } finally {
      setReading(false);
    }
  }
  function remove() {
    const next = { ...settings, themes: settings.themes.filter((t) => t.id !== id) };
    for (const m of modes) if (next[m] === id) next[m] = "default";
    update(next);
    select(resolveTheme(library, next, mode).theme, mode);
    picker.current?.focus();
  }
  function discard() {
    setDraft(undefined);
    setAck(undefined);
    setPreview(undefined);
    setDeleting(undefined);
    setImportError("");
    setIgnored([]);
    save.clearError();
    picker.current?.focus();
  }
  function submit() {
    save.send(
      save.attempt?.payload ?? {
        version: String(current.version),
        settings: JSON.stringify(settings),
      },
      ({ version }) => {
        setAck(version);
        setIgnored([]);
        committed(version);
      },
    );
  }
  return (
    <div className="stack">
      <LeaveGuard
        active={guard}
        message="Leaving clears your appearance edits. A submitted save may still finish."
      />
      <fieldset disabled={locked} className="stack">
        <section className="panel appearance-slots" aria-label="Account themes">
          {modes.map((m) => {
            const { missing } = resolveTheme(library, settings, m);
            const defaultName = resolveTheme(library, undefined, m).theme.palette.name;
            return (
              <div key={m}>
                <label>
                  <span className="row">
                    {m === "light" ? <Sun /> : <Moon />}
                    {m === "light" ? "Light theme" : "Dark theme"}
                  </span>
                  <select value={settings[m]} onChange={(e) => choose(m, e.target.value)}>
                    <option value="default">Installation default · {defaultName}</option>
                    {missing && settings[m] !== "default" && (
                      <option disabled value={missing}>
                        {missing} (unavailable)
                      </option>
                    )}
                    {options(groups, m)}
                  </select>
                </label>
                {missing && (
                  <p role="status">
                    Using Git Platform because {missing} has no {m} palette. Choose a replacement or
                    keep this selection.
                  </p>
                )}
              </div>
            );
          })}
          <button
            onClick={() => {
              update({ ...settings, light: "default", dark: "default" });
              setPreview(undefined);
              setIgnored([]);
            }}
            disabled={settings.light === "default" && settings.dark === "default"}
          >
            Reset selections
          </button>
          <p className="subtle">
            Your themes sync across devices. Choose System, Light or Dark separately on each device.
          </p>
        </section>
        <div className="appearance-workspace">
          <section className="panel stack appearance-editor">
            <div className="row">
              <h2>Theme library</h2>
              <span className="subtle push">
                {settings.themes.length} of {limits.themes} personal
              </span>
            </div>
            <label>
              Preview and edit
              <select
                ref={picker}
                value={id}
                onChange={(e) =>
                  select(
                    themes.find((t) => t.id === e.target.value)!,
                    mode,
                  )
                }
              >
                {options(groups)}
              </select>
            </label>
            <div className="row">
              <button
                disabled={full}
                onClick={() =>
                  add({
                    name: "New theme",
                    version: 1,
                    appearance: mode,
                    canvas: defaults[mode].canvas,
                    accent: defaults[mode].accent,
                  })
                }
              >
                <Plus />
                Create
              </button>
              <button
                disabled={full || !validName(palette.name) || !!paletteError(palette)}
                onClick={() =>
                  add({
                    ...palette,
                    name:
                      Array.from(palette.name)
                        .slice(0, limits.name - 5)
                        .join("") + " copy",
                  })
                }
              >
                <Copy />
                Duplicate
              </button>
              <input
                type="file"
                hidden
                ref={file}
                accept=".json,application/json"
                aria-label="Import palette file"
                onChange={(e) => {
                  const item = e.target.files?.[0];
                  e.target.value = "";
                  if (item) void read(item);
                }}
              />
              <button disabled={full} onClick={() => file.current?.click()}>
                <Upload />
                {reading ? "Reading…" : "Import"}
              </button>
              {validName(palette.name) && !paletteError(palette) && (
                <a
                  className="button"
                  href={
                    "data:application/json;charset=utf-8," +
                    encodeURIComponent(JSON.stringify(palette, null, 2))
                  }
                  download="palette.json"
                >
                  <Download />
                  Export
                </a>
              )}
            </div>
            {full && <p className="subtle">Delete a personal theme to make room for another.</p>}
            {importError && (
              <p className="problem" role="alert">
                {importError}
              </p>
            )}
            {ignored.length > 0 && (
              <p role="status">Ignored T3 Code colors · {ignored.join(", ")}</p>
            )}
            {personal ? (
              <label>
                Theme name
                <input
                  ref={name}
                  value={palette.name}
                  autoComplete="off"
                  aria-invalid={!validName(palette.name)}
                  onChange={(e) => edit({ ...palette, name: e.target.value })}
                />
                {!validName(palette.name) && (
                  <span className="old" role="alert">
                    Enter a nonblank name of up to 64 printable characters.
                  </span>
                )}
              </label>
            ) : (
              <p className="subtle">
                Duplicate to customize this theme, or import a JSON palette up to 16 KiB.
              </p>
            )}
            <div className="row">
              {modes.map((m) =>
                covers(palette, m) ? (
                  <button key={m} aria-pressed={mode === m} onClick={() => select(theme, m)}>
                    {m === "light" ? "Light" : "Dark"}
                  </button>
                ) : (
                  personal && (
                    <button
                      key={m}
                      onClick={() => {
                        edit({
                          ...palette,
                          variants: {
                            ...palette.variants,
                            [m]: { canvas: defaults[m].canvas, accent: defaults[m].accent },
                          },
                        });
                        setPreview({ id, mode: m });
                      }}
                    >
                      Add {m} variant
                    </button>
                  )
                ),
              )}
              {settings[mode] !== id && (
                <button className="push" onClick={() => choose(mode, id)}>
                  Use for {mode}
                </button>
              )}
            </div>
            <PaletteFields palette={palette} mode={mode} edit={edit} personal={personal} />
            {personal &&
              (deleting === id ? (
                <div className="notice stack">
                  <p>
                    Delete “{palette.name}”? Any selections using it will return to the installation
                    default when you save.
                  </p>
                  <div className="row">
                    <button
                      autoFocus
                      onClick={() => {
                        setDeleting(undefined);
                        requestAnimationFrame(() => deleteButton.current?.focus());
                      }}
                    >
                      Keep theme
                    </button>
                    <button className="danger" onClick={remove}>
                      Confirm delete
                    </button>
                  </div>
                </div>
              ) : (
                <button ref={deleteButton} className="danger" onClick={() => setDeleting(id)}>
                  Delete theme
                </button>
              ))}
          </section>
          <Sample palette={palette} mode={mode} />
        </div>
      </fieldset>
      <div className="appearance-save stack">
        {invalid && (
          <div className="row" role="alert">
            Fix the errors in {invalid.palette.name || "Untitled"} before saving.
            <button
              onClick={() => {
                select(invalid, paletteError(invalid.palette)?.mode ?? mode);
                picker.current?.focus();
              }}
            >
              Review theme
            </button>
          </div>
        )}
        {unavailable && <p role="alert">Choose an available replacement before saving.</p>}
        {save.error && (
          <Problem error={save.error}>
            {save.attempt && "The save may have finished. Retry the same change to check."}
          </Problem>
        )}
        {(conflict || stale) && !save.attempt && (
          <div className="row" role="alert">
            Your saved appearance changed. Reload to discard this draft.
            <button
              disabled={locked}
              onClick={() => {
                discard();
                refresh();
              }}
            >
              Reload saved appearance
            </button>
          </div>
        )}
        <div className="row">
          <button
            className="primary"
            onClick={submit}
            disabled={
              save.pending ||
              reading ||
              waiting ||
              (!save.attempt &&
                (!dirty || !!invalid || unavailable || conflict || stale || state.loading))
            }
          >
            {save.pending ? "Saving…" : save.attempt ? "Retry save" : "Save appearance"}
          </button>
          <button disabled={locked || !draft} onClick={discard}>
            Cancel
          </button>
          <span role="status" className="subtle">
            {ack !== undefined
              ? waiting
                ? state.error
                  ? "Save confirmed. Retry loading your appearance above."
                  : "Save confirmed. Checking current settings…"
                : "Showing the latest saved appearance."
              : dirty
                ? "Unsaved changes"
                : ""}
          </span>
        </div>
      </div>
    </div>
  );
}
