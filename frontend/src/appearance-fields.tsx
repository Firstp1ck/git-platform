import { FileDiff, GitPullRequest, RotateCcw, TriangleAlert } from "lucide-react";
import { useState } from "react";
import {
  colorError,
  explicit,
  hex,
  roles,
  stock,
  type Mode,
  type Palette,
  type Role,
} from "./palette";
import { renderPalette } from "./palette-render";

const labels: Record<Role, string> = {
  canvas: "Canvas",
  accent: "Accent",
  accentForeground: "On accent",
  surface: "Surface",
  surfaceRaised: "Raised surface",
  text: "Text",
  textMuted: "Muted text",
  border: "Border",
  focus: "Focus ring",
  codeBackground: "Code background",
  codeForeground: "Code text",
  diffAdded: "Added text",
  diffRemoved: "Removed text",
  diffAddedBackground: "Added background",
  diffRemovedBackground: "Removed background",
};

function setColor(p: Palette, mode: Mode, role: Role, value?: string): Palette {
  const colors = explicit(p, mode);
  if (value === undefined) delete colors[role];
  else colors[role] = value;
  const variants = { ...p.variants };
  if (mode !== p.appearance) return { ...p, variants: { ...variants, [mode]: colors } };
  // Flatten same-mode overrides so a field never edits a shadowed value.
  delete variants[mode];
  const { canvas, accent, ...rest } = colors;
  return { ...p, canvas: canvas!, accent: accent!, colors: rest, variants };
}

export function PaletteFields({
  palette,
  mode,
  edit,
  personal,
}: {
  palette: Palette;
  mode: Mode;
  edit: (p: Palette) => void;
  personal: boolean;
}) {
  const values = explicit(palette, mode);
  const error = colorError(values);
  const { colors } = renderPalette(error ? stock.palette : palette, mode);
  function field(role: Role) {
    const required = mode === palette.appearance && (role === "canvas" || role === "accent");
    const value = values[role];
    const invalid = error?.role === role;
    return (
      <div key={role}>
        <label htmlFor={"color-" + role}>{labels[role]}</label>
        <div className="color-row">
          <input
            type="color"
            aria-label={"Pick " + labels[role]}
            disabled={!personal}
            value={value && hex.test(value) ? value : colors[role]}
            onChange={(e) => edit(setColor(palette, mode, role, e.target.value))}
          />
          <input
            id={"color-" + role}
            value={value ?? ""}
            placeholder={colors[role]}
            readOnly={!personal}
            spellCheck={false}
            autoComplete="off"
            aria-invalid={invalid}
            aria-describedby={invalid ? "color-error" : undefined}
            onChange={(e) =>
              edit(setColor(palette, mode, role, e.target.value || (required ? "" : undefined)))
            }
          />
          {personal && !required && (
            <button
              className="icon"
              aria-label={"Reset " + labels[role]}
              title={"Reset " + labels[role]}
              disabled={value === undefined}
              onClick={() => edit(setColor(palette, mode, role))}
            >
              <RotateCcw />
            </button>
          )}
        </div>
      </div>
    );
  }
  return (
    <>
      <div className="color-grid">
        {field("canvas")}
        {field("accent")}
      </div>
      {personal && (
        <details className="role-editor">
          <summary>More colors</summary>
          <p className="subtle">Clear an override to use the suggested color.</p>
          <div className="color-grid">{roles.slice(2).map(field)}</div>
        </details>
      )}
      {error && (
        <p className="problem" role="alert" id="color-error">
          {labels[error.role]} · {error.message}
        </p>
      )}
    </>
  );
}

export function Sample({ palette, mode }: { palette: Palette; mode: Mode }) {
  const [context, setContext] = useState(false);
  const invalid = !!colorError(explicit(palette, mode));
  const { variables } = renderPalette(invalid ? stock.palette : palette, mode);
  return (
    <section className="appearance-preview stack" aria-label="Live preview">
      <h2>{mode === "light" ? "Light" : "Dark"} preview</h2>
      {invalid && <p className="subtle">Showing Git Platform until you fix the colors.</p>}
      <div className="appearance-sample stack" style={{ colorScheme: mode, ...variables }}>
        <div className="row">
          <GitPullRequest />
          <strong>relay / #42</strong>
          <span className="subtle">fix/http → main</span>
        </div>
        <article className="panel">
          <div className="file-title row">
            <FileDiff />
            <strong>src/http.ts</strong>
          </div>
          <div className="sample-diff">
            <code>{"  const delay = 5"}</code>
            <code className="removed">- retry()</code>
            <code className="added">+ retry(delay)</code>
            {context && <code>{"  return result"}</code>}
          </div>
        </article>
        <p className="sample-warning row">
          <TriangleAlert />
          One check is pending.
        </p>
        <button className="primary" aria-expanded={context} onClick={() => setContext(!context)}>
          {context ? "Hide context" : "Show context"}
        </button>
      </div>
    </section>
  );
}
