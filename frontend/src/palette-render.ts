import { contrast } from "./palette-contrast";
import { explicit, stock, type Mode, type Palette, type Role } from "./palette";

const light = {
  canvas: "#e8eff4",
  accent: "#4734bb",
  accentForeground: "#ffffff",
  surface: "#ffffff",
  surfaceRaised: "#f5f8fb",
  text: "#172d40",
  textMuted: "#506679",
  border: "#c8d5df",
  focus: "#4734bb",
  codeBackground: "#ffffff",
  codeForeground: "#172d40",
  diffAdded: "#006346",
  diffRemoved: "#a52844",
  diffAddedBackground: "#e1f7ed",
  diffRemovedBackground: "#ffedf0",
};
const dark = {
  canvas: "#0e151f",
  accent: "#b5acff",
  accentForeground: "#1a153e",
  surface: "#161f2c",
  surfaceRaised: "#1d2939",
  text: "#e1eaf6",
  textMuted: "#acbdd1",
  border: "#344458",
  focus: "#b5acff",
  codeBackground: "#161f2c",
  codeForeground: "#e1eaf6",
  diffAdded: "#7ce3b8",
  diffRemoved: "#ff97a5",
  diffAddedBackground: "#10362e",
  diffRemovedBackground: "#3c202c",
};
export const defaults = { light, dark };

function mix(a: string, b: string, amount: number) {
  return (
    "#" +
    [1, 3, 5]
      .map((i) => {
        const x = parseInt(a.slice(i, i + 2), 16),
          y = parseInt(b.slice(i, i + 2), 16);
        return Math.round(x + (y - x) * amount)
          .toString(16)
          .padStart(2, "0");
      })
      .join("")
  );
}

function readable(fg: string, bg: string) {
  if (contrast(fg, bg) >= 4.5) return fg;
  return contrast("#000000", bg) > contrast("#ffffff", bg) ? "#000000" : "#ffffff";
}

// Shared text, links and focus rings appear over several backgrounds. Keep the
// canvas authoritative when opposite-polarity surfaces would make that impossible.
export function renderPalette(p: Palette, mode: Mode) {
  const base = defaults[mode],
    values = explicit(p, mode);
  const c: Record<Role, string> = { ...base, ...values };
  const { canvas, accent } = c;
  c.text = readable(c.text, canvas);
  const text = c.text;
  const safe = (bg: string) => (contrast(text, bg) >= 4.5 ? bg : canvas);
  c.surface = safe(c.surface);
  const surface = c.surface;
  c.surfaceRaised = safe(values.surfaceRaised ?? mix(surface, canvas, 0.46));
  const raised = c.surfaceRaised;
  const tint = safe(mix(surface, accent, 0.11));
  const hover = safe(mix(surface, accent, 0.05));
  const backgrounds = [canvas, surface, raised, tint, hover];
  function common(fg: string, minimum = 4.5) {
    return backgrounds.every((bg) => contrast(fg, bg) >= minimum) ? fg : text;
  }
  c.textMuted = common(c.textMuted);
  c.focus = common(values.focus ?? accent, 3);
  c.accentForeground = readable(c.accentForeground, accent);
  c.codeBackground = values.codeBackground ?? surface;
  c.codeForeground = readable(values.codeForeground ?? text, c.codeBackground);
  c.diffAdded = readable(c.diffAdded, c.diffAddedBackground);
  c.diffRemoved = readable(c.diffRemoved, c.diffRemovedBackground);
  c.border = values.border ?? mix(surface, text, 0.21);
  const link = common(accent),
    danger = common(base.diffRemoved),
    success = common(base.diffAdded);
  const warning = mode === "light" ? "#ffedaf" : "#473716";
  const hoverAccent = mix(accent, c.accentForeground, 0.09);
  const variables: Record<string, string> = {
    "--canvas": canvas,
    "--surface": surface,
    "--raised": raised,
    "--inactive": raised,
    "--inset": raised,
    "--ink": text,
    "--muted": c.textMuted,
    "--secondary": c.textMuted,
    "--edge": c.border,
    "--line": c.border,
    "--control-edge": common(values.border ?? mix(surface, text, 0.5), 3),
    "--accent": accent,
    "--on-violet": c.accentForeground,
    "--violet": link,
    "--focus": c.focus,
    "--tint": tint,
    "--hover": hover,
    "--button-hover": hover,
    "--primary-edge": link,
    "--primary-hover": contrast(c.accentForeground, hoverAccent) >= 4.5 ? hoverAccent : accent,
    "--disabled": c.textMuted,
    "--spruce": success,
    "--red": danger,
    "--error-bg": raised,
    "--error-text": danger,
    "--error-border": danger,
    "--mast-edge": c.border,
    "--mast-line": link,
    "--entry-edge": c.border,
    "--folder-bg": tint,
    "--folder": link,
    "--separator": c.textMuted,
    "--tab-hover": link,
    "--icon": c.textMuted,
    "--file-edge": c.border,
    "--tracks": raised,
    "--code-bg": c.codeBackground,
    "--space-code-bg": c.codeBackground,
    "--code-focus": contrast(c.focus, c.codeBackground) >= 3 ? c.focus : c.codeForeground,
    "--diff-numbers": "currentColor",
    "--code": c.codeForeground,
    "--numbers": c.codeForeground,
    "--numbers-bg": "transparent",
    "--diff-added": c.diffAdded,
    "--diff-removed": c.diffRemoved,
    "--added-bg": c.diffAddedBackground,
    "--removed-bg": c.diffRemovedBackground,
    "--metadata": c.codeForeground,
    "--hunk-bg": tint,
    "--hunk": link,
    "--match-bg": warning,
    "--match": readable(text, warning),
    "--warning-bg": warning,
    "--warning": readable(text, warning),
    "--log-heading": raised,
    "--log-hit": tint,
    "--selected-edge": link,
    "--space-edge": c.border,
    "--space-bg": raised,
    "--role-bg": tint,
    "--role": success,
  };
  // Stock stays entirely CSS-driven, including before the first client render.
  const original = explicit(stock.palette, mode);
  if (Object.entries(values).every(([key, value]) => value === original[key as Role]))
    return { colors: base, variables: {} };
  return { colors: c, variables };
}
