import { z } from "zod";
import { contrast } from "./palette-contrast";

export const modes = ["light", "dark"] as const;
export type Mode = (typeof modes)[number];
export const roles = [
  "canvas",
  "accent",
  "accentForeground",
  "surface",
  "surfaceRaised",
  "text",
  "textMuted",
  "border",
  "focus",
  "codeBackground",
  "codeForeground",
  "diffAdded",
  "diffRemoved",
  "diffAddedBackground",
  "diffRemovedBackground",
] as const;
export type Role = (typeof roles)[number];
export type Colors = Partial<Record<Role, string>>;
export const limits = { themes: 16, name: 64, paletteBytes: 16384 };
export const hex = /^#[\da-fA-F]{6}$/;
const color = z.string().regex(hex);
const colors = z.partialRecord(z.enum(roles), color);
const mode = z.enum(modes);
export function validName(value: string) {
  return (
    !!value.trim() &&
    Array.from(value).length <= limits.name &&
    !/[^\p{L}\p{M}\p{N}\p{P}\p{S} ]/u.test(value)
  );
}
const portable = z.strictObject({
  version: z.literal(1),
  name: z.string().refine(validName),
  appearance: mode,
  canvas: color,
  accent: color,
  colors: colors.optional(),
  variants: z.partialRecord(mode, colors).optional(),
});
export type Palette = z.infer<typeof portable>;
export type Theme = { id: string; palette: Palette };
export function covers(p: Palette, mode: Mode) {
  return p.appearance === mode || !!p.variants?.[mode];
}

export function explicit(p: Palette, mode: Mode): Colors {
  const base = p.appearance === mode ? { canvas: p.canvas, accent: p.accent, ...p.colors } : {};
  return { ...base, ...p.variants?.[mode] };
}

const pairs: [Role, Role, number][] = [
  ["text", "canvas", 4.5],
  ["text", "surface", 4.5],
  ["text", "surfaceRaised", 4.5],
  ["textMuted", "canvas", 4.5],
  ["textMuted", "surface", 4.5],
  ["textMuted", "surfaceRaised", 4.5],
  ["accentForeground", "accent", 4.5],
  ["codeForeground", "codeBackground", 4.5],
  ["diffAdded", "diffAddedBackground", 4.5],
  ["diffRemoved", "diffRemovedBackground", 4.5],
  ["focus", "canvas", 3],
  ["focus", "surface", 3],
  ["focus", "surfaceRaised", 3],
];

export function colorError(values: Colors) {
  for (const role of roles) {
    if (values[role] !== undefined && !hex.test(values[role]))
      return { role, message: "Enter six hex digits after #." };
  }
  for (const [role, background, minimum] of pairs) {
    const fg = values[role],
      bg = values[background];
    if (fg && bg && contrast(fg, bg) < minimum)
      return {
        role,
        message: `${role} needs at least ${minimum}∶1 contrast against ${background}.`,
      };
  }
}

export function paletteError(p: Palette) {
  for (const mode of modes) {
    const error = colorError(explicit(p, mode));
    if (error) return { mode, ...error };
  }
}
export const palette = portable.refine((p) => !paletteError(p));
const builtinNames = ["stock", "graphite", "midnight", "forest", "paper", "contrast"] as const;
const builtinId = z.enum(builtinNames.map((id) => "builtin:" + id));
const personalId = z.string().regex(/^personal:[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/);
const sharedId = z.string().regex(/^shared:[a-z][a-z0-9-]{0,47}$/);
const publicId = z.union([builtinId, sharedId]);
const selection = z.union([z.literal("default"), publicId, personalId]);
function distinct(themes: Theme[]) {
  return new Set(themes.map((t) => t.id)).size === themes.length;
}
export const catalog = z.object({
  configuration: z.enum(["absent", "invalid", "ready"]),
  light: publicId,
  dark: publicId,
  themes: z.array(z.object({ id: sharedId, palette })).refine(distinct),
});
export type Catalog = z.infer<typeof catalog>;
const settings = z
  .strictObject({
    light: selection,
    dark: selection,
    themes: z
      .array(z.strictObject({ id: personalId, palette }))
      .max(limits.themes)
      .refine(distinct),
  })
  .refine((s) =>
    modes.every(
      (mode) =>
        !s[mode].startsWith("personal:") ||
        s.themes.some((t) => t.id === s[mode] && covers(t.palette, mode)),
    ),
  );
export type Settings = z.infer<typeof settings>;
const version = z.number().int().nonnegative();
export const appearance = z.object({ user: z.string().min(1), version, settings });
export type Appearance = z.infer<typeof appearance>;
export const acknowledgement = z.object({ version });

type BaseColors = Colors & { canvas: string; accent: string };
function builtin(
  id: (typeof builtinNames)[number],
  name: string,
  light: BaseColors,
  dark: BaseColors,
): Theme {
  const { canvas, accent, ...colors } = light;
  return {
    id: "builtin:" + id,
    palette: {
      version: 1,
      name,
      appearance: "light",
      canvas,
      accent,
      colors,
      variants: { dark },
    },
  };
}
export const stock = builtin(
  "stock",
  "Git Platform",
  { canvas: "#e8eff4", accent: "#4734bb" },
  { canvas: "#0e151f", accent: "#b5acff" },
);
export const builtins = [
  stock,
  builtin(
    "graphite",
    "Graphite",
    { canvas: "#eceef0", accent: "#394451", text: "#202327" },
    { canvas: "#17191c", accent: "#ccd4dc", surface: "#23262b", text: "#f3f5f7" },
  ),
  builtin(
    "midnight",
    "Midnight",
    { canvas: "#e5ebff", accent: "#2645ad", text: "#131f48" },
    { canvas: "#070d23", accent: "#94afff", surface: "#101b39", text: "#e7eeff" },
  ),
  builtin(
    "forest",
    "Forest",
    { canvas: "#e5f0e9", accent: "#116040", surface: "#fbfffc", text: "#173628" },
    { canvas: "#0c1e19", accent: "#86dfac", surface: "#162d25", text: "#e2f4eb" },
  ),
  builtin(
    "paper",
    "Warm Paper",
    { canvas: "#f3ead8", accent: "#89451e", surface: "#fffaf0", text: "#392b1e" },
    { canvas: "#241d18", accent: "#ffbe81", surface: "#332a23", text: "#fcf1db" },
  ),
  builtin(
    "contrast",
    "High Contrast",
    {
      canvas: "#ffffff",
      accent: "#000099",
      text: "#000000",
      textMuted: "#111111",
      border: "#000000",
    },
    {
      canvas: "#000000",
      accent: "#ffff00",
      surface: "#000000",
      text: "#ffffff",
      textMuted: "#ffffff",
      border: "#ffffff",
    },
  ),
];
export const fallback: Catalog = {
  configuration: "absent",
  light: stock.id,
  dark: stock.id,
  themes: [],
};

export function resolveTheme(catalog: Catalog, settings: Settings | undefined, mode: Mode) {
  const choice = settings?.[mode] ?? "default";
  const id = choice === "default" ? catalog[mode] : choice;
  const theme = [...builtins, ...catalog.themes, ...(settings?.themes ?? [])].find(
    (t) => t.id === id && covers(t.palette, mode),
  );
  return { theme: theme ?? stock, missing: theme ? undefined : id };
}
