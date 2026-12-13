import { expect, test } from "bun:test";
import manifest from "../../../wiki/fixtures/extensions.json";
import sample from "../../../wiki/fixtures/integrations.json";
import {
  attribution,
  canRetry,
  contribution,
  contributions,
  deliveries,
  delivery,
  hooks,
  extensions,
  installedManifest,
  matchesCatalog,
  policy,
} from "../../src/integrations";
import { returnTarget } from "../../src/routes";

test("integration responses preserve visibility generations, public labels and private moderation fields", () => {
  for (const item of [sample.hooks, sample.overflow, sample.absent, sample.invalid])
    expect<unknown>(hooks.parse(item)).toEqual(item);
  for (const item of [sample.pending, sample.issue, sample.accepted, sample.rejected])
    expect<unknown>(contribution.parse(item)).toEqual(item);
  expect<unknown>(contributions.parse(sample.contributions)).toEqual(sample.contributions);
  expect<unknown>(policy.parse(sample.policy)).toEqual(sample.policy);
  expect(policy.safeParse({ ...sample.policy, visibility_version: undefined }).success).toBe(false);
  expect(
    hooks.safeParse({
      ...sample.hooks,
      destinations: [{ ...sample.hooks.destinations[0], revision: "" }],
    }).success,
  ).toBe(false);
  for (const item of [sample.attribution, sample.ordinary])
    expect<unknown>(attribution.parse(item)).toEqual(item);
});

test("retry is limited to previous failures inside the eligible day with an active subscription", () => {
  expect<unknown>(deliveries.parse(sample.deliveries)).toEqual(sample.deliveries);
  const now = Date.parse("2026-12-12T19:00:15Z");
  const active = hooks.parse(sample.hooks);
  for (const item of [
    sample.initial,
    sample.expired,
    sample.stopped,
    sample.sending,
    sample.delivered,
  ]) {
    expect<unknown>(delivery.parse(item)).toEqual(item);
    expect(canRetry(delivery.parse(item), active, now)).toBeFalsy();
  }
  for (const item of [sample.delivery, sample.retryable]) {
    const d = delivery.parse(item);
    expect<unknown>(d).toEqual(item);
    expect(canRetry(d, active, now)).toBe(true);
    expect(canRetry(d, active, Date.parse("2026-12-13T19:00:00Z"))).toBe(false);
    expect(canRetry(d, hooks.parse(sample.invalid), now)).toBe(false);
    expect(canRetry(d, { ...active, items: [] }, now)).toBe(false);
  }
});
test("only positive contribution links survive sign-in", () => {
  for (const path of [
    "/repos/7/contributions?state=rejected&before=33",
    "/repos/7/contributions/27",
  ])
    expect(returnTarget("?next=" + encodeURIComponent(path))).toBe(path);
  for (const id of ["0", "001", "new", "27/28", "1234567890123456789"])
    expect(returnTarget("?next=/repos/7/contributions/" + id)).toBe("/");
});

test("installed details require the original ID, name and revision even with a matching generation", () => {
  const list = hooks.parse(sample.hooks);
  const item = list.items[0]!;
  const binding = { name: item.name, revision: list.destinations[0]!.revision };
  const approved = { ...binding, id: item.id };
  const catalog = extensions.parse({
    configuration: "ready",
    destinations: [{ ...binding, manifest }],
    subscriptions: [approved],
  });
  expect(matchesCatalog(list, catalog)).toBe(true);
  expect(matchesCatalog(list, { ...catalog, configuration: "invalid" })).toBe(false);
  expect<unknown>(installedManifest(item, catalog)).toEqual(manifest);
  for (const change of [{ id: 4 }, { revision: "c".repeat(64) }, { name: "other" }]) {
    const rotated = { ...catalog, subscriptions: [{ ...approved, ...change }] };
    expect(installedManifest(item, rotated)).toBeUndefined();
  }
  for (const change of [
    { helpPath: "//other.invalid" },
    { helpPath: "/help/../events" },
    { allowedEvents: ["issue.opened", "issue.opened"] },
    { allowedEvents: [] },
    { manifestVersion: 2 },
  ]) {
    expect(
      extensions.safeParse({
        ...catalog,
        destinations: [{ ...binding, manifest: { ...manifest, ...change } }],
      }).success,
    ).toBe(false);
  }
});
