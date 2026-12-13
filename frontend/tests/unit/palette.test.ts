import { expect, test } from "bun:test";
import fixtures from "../../../wiki/fixtures/appearance.json";
import contract from "../../../wiki/fixtures/appearance-contract.json";
import {
  acknowledgement,
  appearance,
  builtins,
  catalog,
  covers,
  explicit,
  limits,
  modes,
  palette,
  resolveTheme,
  roles,
  stock,
  type Colors,
  type Role,
} from "../../src/palette";
import { contrast } from "../../src/palette-contrast";
import { renderPalette } from "../../src/palette-render";
import { importPalette } from "../../src/palette-import";
import { returnTarget, signIn } from "../../src/routes";

const saved = appearance.parse(fixtures.saved);
const shared = catalog.parse(fixtures.catalog);
const fjord = saved.settings.themes[0]!.palette;
const harbor = shared.themes[0]!.palette;
test("both libraries reject explicit text and focus colors that disappear on surfaces", () => {
  for (const colors of contract.invalidContrast) {
    expect(palette.safeParse({ ...fjord, colors }).success).toBe(false);
    const themes = [{ id: "shared:harbor", palette: { ...harbor, colors } }];
    expect(catalog.safeParse({ ...shared, themes }).success).toBe(false);
  }
});

test("portable roles, limits, identifiers, revisions and login return match the wire examples", () => {
  expect(contract.roles).toEqual([...roles]);
  expect(limits).toEqual(contract.limits);
  expect(builtins.map((t) => t.id)).toEqual(contract.builtins.map((id) => "builtin:" + id));
  expect(appearance.parse(fixtures.initial)).toEqual(fixtures.initial);
  expect<unknown>(saved).toEqual(fixtures.saved);
  expect<unknown>(shared).toEqual(fixtures.catalog);
  expect(acknowledgement.parse(fixtures.ack)).toEqual({ version: 1 });
  expect(returnTarget(signIn({ pathname: "/account/appearance", search: "" }).slice(6))).toBe(
    "/account/appearance",
  );
  expect(returnTarget("?next=/account/appearance/unknown")).toBe("/");
  const parse = (changes: object) =>
    appearance.safeParse({ ...saved, settings: { ...saved.settings, ...changes } }).success;
  for (const dark of [
    "shared:2",
    "shared:Mixed",
    "personal:missing",
    "builtin:winter",
    "personal:315462ee-e4c8-477d-b982-810f5bb7a090",
  ])
    expect(parse({ dark })).toBe(false);
  expect(parse({ themes: [...saved.settings.themes, ...saved.settings.themes] })).toBe(false);
  const themes = Array.from({ length: 17 }, () => ({
    id: "personal:" + crypto.randomUUID(),
    palette: harbor,
  }));
  expect(parse({ dark: "default", themes })).toBe(false);
  expect(parse({ dark: "default", themes: themes.slice(1) })).toBe(true);
  expect(parse({ light: themes[0]!.id, dark: "default", themes: [themes[0]] })).toBe(false);
});

test("explicit stock survives a changed default and a missing mode falls back without changing its ID", () => {
  expect(resolveTheme(shared, undefined, "dark").theme.palette).toEqual(harbor);
  expect(resolveTheme(shared, { ...saved.settings, dark: stock.id }, "dark").theme).toBe(stock);
  const settings = { ...saved.settings, light: "shared:harbor" };
  expect(resolveTheme(shared, settings, "light")).toEqual({
    theme: stock,
    missing: "shared:harbor",
  });
  expect(resolveTheme({ ...shared, themes: [] }, settings, "dark").theme.palette).toEqual(fjord);
  expect(covers(harbor, "light")).toBe(false);
  expect(explicit(fjord, "light")).toEqual({ canvas: "#ECEFF4", accent: "#4C6A89" });
  expect(explicit({ ...fjord, variants: { dark: { canvas: "#123456" } } }, "dark")).toEqual({
    ...fjord.colors,
    canvas: "#123456",
    accent: "#88C0D0",
  });
});
test("reject unsafe explicit pairs, including same-mode overrides, before rendering", () => {
  const pairs: [Role, Role][] = [
    ["text", "canvas"],
    ["text", "surface"],
    ["textMuted", "canvas"],
    ["accentForeground", "accent"],
    ["codeForeground", "codeBackground"],
    ["diffAdded", "diffAddedBackground"],
    ["diffRemoved", "diffRemovedBackground"],
    ["focus", "canvas"],
  ];
  for (const [fg, bg] of pairs) {
    const colors = { [fg]: "#ffffff", [bg]: "#eeeeee" };
    for (const p of [
      { ...harbor, colors },
      { ...harbor, variants: { light: colors } },
      { ...harbor, colors: { [fg]: "#ffffff" }, variants: { dark: { [bg]: "#eeeeee" } } },
    ]) {
      expect(palette.safeParse(p).success).toBe(false);
      expect(() => importPalette(JSON.stringify(p))).toThrow();
    }
  }
  expect(
    palette.safeParse({ ...harbor, canvas: "#ffffff", colors: { focus: "#888888" } }).success,
  ).toBe(true);
  expect(
    palette.safeParse({ ...harbor, canvas: "#ffffff", colors: { textMuted: "#888888" } }).success,
  ).toBe(false);
});
test("contrast is corrected for derived pairs on light, dark and mixed canvases", () => {
  expect(contrast("#ffffff", "#000000")).toBe(21);
  const custom: Colors[] = [
    { accent: "#ffffff", canvas: "#ffffff", surface: "#000000" },
    {
      canvas: "#777777",
      accent: "#000000",
      surfaceRaised: "#ffffff",
      diffAddedBackground: "#005639",
      diffRemovedBackground: "#992233",
      codeBackground: "#777777",
    },
    { canvas: "#000000", surfaceRaised: "#eeeeee", surface: "#111111" },
  ];
  for (const p of [
    ...builtins.map((t) => t.palette),
    fjord,
    ...custom.map((colors) => ({ ...harbor, colors })),
  ]) {
    expect(palette.safeParse(p).success).toBe(true);
    for (const mode of modes) {
      if (!covers(p, mode)) continue;
      const { colors: c, variables: v } = renderPalette(p, mode);
      for (const bg of [c.canvas, c.surface, c.surfaceRaised]) {
        for (const fg of [c.text, c.textMuted, v["--violet"] ?? c.accent])
          expect(contrast(fg, bg)).toBeGreaterThanOrEqual(4.5);
        expect(contrast(c.focus, bg)).toBeGreaterThanOrEqual(3);
      }
      for (const [fg, bg] of [
        [c.accentForeground, c.accent],
        [c.diffAdded, c.diffAddedBackground],
        [c.diffRemoved, c.diffRemovedBackground],
        [c.codeForeground, c.codeBackground],
      ] as const)
        expect(contrast(fg, bg)).toBeGreaterThanOrEqual(4.5);
    }
  }
});

test("control borders stay visible even when a palette hides its decorative borders", () => {
  const p = {
    ...stock.palette,
    canvas: "#ffffff",
    colors: { surface: "#ffffff", border: "#ffffff" },
  };
  const { colors, variables } = renderPalette(p, "light");
  for (const bg of [colors.canvas, colors.surface, colors.surfaceRaised])
    expect(contrast(variables["--control-edge"]!, bg)).toBeGreaterThanOrEqual(3);
  expect(variables["--edge"]).toBe("#ffffff");
});

test("portable round trip and T3 subset keep variants and report ignored colors", () => {
  expect(importPalette(JSON.stringify(fjord)).palette).toEqual(fjord);
  const source = {
    version: 1,
    id: "fjord",
    appearance: "dark",
    name: "Fjord",
    colors: { canvas: fjord.canvas, accent: fjord.accent, toolbar: "#ffffff" },
    variants: { light: { sidebar: "#ffffff", canvas: "#eeeeee" } },
  };
  const result = importPalette(JSON.stringify(source));
  expect(result.ignored).toEqual(["toolbar", "sidebar"]);
  expect(result.palette.variants).toEqual({ light: { canvas: "#eeeeee" } });
  expect(result.palette).not.toHaveProperty("id");
  expect(importPalette(JSON.stringify(result.palette)).palette).toEqual(result.palette);
});
test("imports reject oversized files, invalid names, unknown fields, executable and non-color values", () => {
  for (const bad of [
    { version: true },
    { version: 2 },
    { version: "1" },
    { version: 1.1 },
    { name: " " },
    { name: "a\nb" },
    { name: "a".repeat(65) },
    { name: "a\u00a0b" },
    { appearance: "system" },
    { canvas: undefined },
    { accent: null },
    { canvas: "#fff" },
    { accent: "url(https://example.org)" },
    { colors: { css: "#ffffff" } },
    { variants: { dark: { colors: { focus: "#ffffff" } } } },
    { colors: { sidebar: "var(--accent)" } },
    { colors: { sidebar: "#ffffff" } },
    { id: "foreign", colors: { sidebar: "#ffffff" } },
    { id: "mixed", colors: { canvas: "#ffffff", accent: "#000000", sidebar: "#ffffff" } },
    { colors: { unknown: "#000000" } },
    { id: "extra", colors: { text: "#ffffff" } },
    { colors: { ["__proto__"]: "#ffffff" } },
    { css: "*{}" },
    { script: "run()" },
    { variants: { light: { text: "red" } } },
  ]) {
    expect(() => importPalette(JSON.stringify({ ...harbor, ...bad }))).toThrow();
  }
  expect(() => importPalette("{")).toThrow();
  const text = JSON.stringify({ ...harbor, name: "🌲".repeat(64) });
  const bytes = new TextEncoder().encode(text).length;
  expect(importPalette(text + " ".repeat(16384 - bytes)).palette.name).toHaveLength(128);
  expect(() => importPalette(text + " ".repeat(16385 - bytes))).toThrow(/16 KiB/);
});
