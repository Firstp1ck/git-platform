import { z } from "zod";
import {
  hex,
  limits,
  modes,
  palette,
  paletteError,
  roles,
  validName,
  type Colors,
  type Palette,
} from "./palette";

// T3 exports may put all colors inside the colors object. Only known T3
// roles may be discarded, and even discarded values must be opaque hex.
const extra = [
  "chrome",
  "toolbar",
  "toolbarForeground",
  "toolbarBorder",
  "toolbarControl",
  "toolbarControlForeground",
  "toolbarControlHover",
  "surfaceOverlay",
  "input",
  "secondary",
  "secondaryForeground",
  "muted",
  "mutedForeground",
  "placeholder",
  "secondaryLabel",
  "iconMuted",
  "error",
  "errorForeground",
  "errorSurface",
  "warning",
  "warningForeground",
  "warningSurface",
  "update",
  "updateForeground",
  "updateSurface",
  "accentSurface",
  "accentSurfaceForeground",
  "messageSurface",
  "messageForeground",
  "messageAction",
  "messageActionForeground",
  "messageActionHover",
  "sidebar",
  "sidebarForeground",
  "sidebarMutedForeground",
  "sidebarControlSurface",
  "sidebarRowHover",
  "sidebarRowActive",
  "sidebarRowSelected",
  "sidebarBorder",
  "terminalBackground",
  "terminalForeground",
  "terminalCursor",
  "terminalSelection",
  "terminalScrollbar",
  "terminalScrollbarHover",
];
const color = z.string().regex(hex);
const t3Colors = z.partialRecord(z.enum([...roles, ...extra]), color);
const id = z.string().regex(/^[a-z0-9-]+$/);
const file = z.strictObject({
  version: z.literal(1),
  name: z.string().refine(validName),
  appearance: z.enum(modes),
  canvas: color.optional(),
  accent: color.optional(),
  colors: t3Colors.optional(),
  variants: z.partialRecord(z.enum(modes), t3Colors).optional(),
  id: id.optional(),
  managed: z.boolean().optional(),
  collection: z.strictObject({ id, label: z.string().refine(validName) }).optional(),
});

export function importPalette(text: string) {
  if (new TextEncoder().encode(text).length > limits.paletteBytes)
    throw new Error("Choose a file up to 16 KiB.");
  let data: unknown;
  try {
    data = JSON.parse(text, (key, value) => {
      if (key === "__proto__") throw new Error();
      return value;
    });
  } catch {
    throw new Error("Choose a valid JSON file.");
  }
  const result = file.safeParse(data);
  if (!result.success)
    throw new Error(
      "Use a version 1 palette with a printable name, light or dark appearance and only supported #RRGGBB colors.",
    );
  const source = result.data;
  const ignored = new Set<string>();
  function subset(colors: Record<string, string | undefined>) {
    const kept: Colors = {};
    for (const [key, value] of Object.entries(colors)) {
      if (extra.includes(key)) ignored.add(key);
      else kept[key as keyof Colors] = value;
    }
    return kept;
  }
  const colors = source.colors && subset(source.colors);
  const variants =
    source.variants &&
    Object.fromEntries(
      Object.entries(source.variants).map(([mode, colors]) => [mode, subset(colors)]),
    );
  const t3 =
    ignored.size > 0 ||
    (source.id && !source.canvas && !source.accent && colors?.canvas && colors.accent);
  if (!t3 && (source.id || source.collection || source.managed !== undefined))
    throw new Error("Remove unsupported palette fields.");
  const canvas = source.canvas ?? (t3 && colors?.canvas);
  const accent = source.accent ?? (t3 && colors?.accent);
  if (!canvas || !accent) throw new Error("Include a canvas and an accent color.");
  const p: Palette = {
    version: 1,
    name: source.name,
    appearance: source.appearance,
    canvas,
    accent,
    colors,
    variants,
  };
  const issue = paletteError(p);
  if (issue) throw new Error(issue.mode + " · " + issue.message);
  return { palette: palette.parse(p), ignored: [...ignored] };
}
