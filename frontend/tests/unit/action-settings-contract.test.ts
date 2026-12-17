import { expect, test } from "bun:test";
import settings from "../../../wiki/fixtures/actions-settings.json";
import variables from "../../../wiki/fixtures/actions.json";
import {
  draftFor,
  environmentDetail,
  environmentList,
  receipt as environmentReceipt,
  save,
} from "../../src/action-environments";
import { problem, receipt as secretReceipt, secretList } from "../../src/action-secrets";
import {
  receipt as variableReceipt,
  variableDetail,
  variableList,
} from "../../src/action-variables";

test("environment rules match the selected listing and replacement receipt", () => {
  const rules = settings.environment_show;
  const item = environmentList.parse({ items: [rules] }).items[0]!;
  const detail = environmentDetail(item);
  expect(detail.parse(rules)).toEqual(item);
  const { receiver, ...missing } = rules;
  for (const invalid of [missing, { ...rules, name: "other" }, { ...rules, version: 3 }])
    expect(detail.safeParse(invalid).success).toBe(false);

  const draft = draftFor({ ...item, version: 3 });
  const replace = environmentReceipt(save({ ...draft, binding: "choose", destination: receiver }));
  expect(replace.parse(settings.environment_set)).toEqual({
    name: item.name,
    version: item.version,
  });
  expect(replace.safeParse({ ...settings.environment_set, version: 3 }).success).toBe(false);
  const remove = environmentReceipt({
    name: item.name,
    version: settings.environment_secret_deleted.version,
    rules: null,
  });
  expect(remove.parse(settings.environment_deleted).deleted).toBe(true);
});

for (const prefix of ["", "environment_"] as const) {
  const scope = prefix ? "environment" : "repository";
  test(`${scope} secret metadata and receipts use the correct revision`, () => {
    const environment = prefix ? "production" : null;
    const listing = settings[`${prefix}secret_list`];
    const schema = secretList(environment);
    const list = schema.parse(listing);
    const row = list.items[0]!;
    const set = settings[`${prefix}secret_set`];
    const deleted = settings[`${prefix}secret_deleted`];
    const create = secretReceipt({
      name: "DEPLOY",
      environment,
      operation: "Create",
      version: prefix ? 1 : 0,
    });
    expect(create.parse(set)).toEqual(set);
    expect(row.version).toBe(set.version);
    expect(create.safeParse({ ...set, name: "OTHER" }).success).toBe(false);

    const change = {
      name: "DEPLOY",
      environment,
      operation: "Delete",
      version: prefix ? 4 : 2,
    } as const;
    expect(problem(change, list)).toBeNull();
    expect(problem({ ...change, version: prefix ? row.version : 4 }, list)).toMatch(/out of date/);
    const remove = secretReceipt(change);
    expect(remove.parse(deleted).deleted).toBe(true);
    expect(remove.safeParse({ ...deleted, version: change.version }).success).toBe(false);

    const { updated_by: _actor, ...missing } = row;
    for (const invalid of [missing, { ...row, value: null }, { ...row, version: 0 }])
      expect(schema.safeParse({ ...listing, items: [invalid] }).success).toBe(false);
    expect(secretList(prefix ? null : "production").safeParse(listing).success).toBe(false);
    if (prefix) {
      expect(schema.safeParse({ ...listing, version: 2 }).success).toBe(false);
      expect(schema.safeParse({ ...listing, environment: "other" }).success).toBe(false);
    }
  });

  test(`${scope} variable list, detail and receipts agree with the shared examples`, () => {
    const environment = prefix ? "Production" : null;
    const listing = variables[`${prefix}variable_list`];
    const list = variableList(environment).parse(listing);
    const item = list.items[0]!;
    const show = variables[`${prefix}variable_show`];
    const detail = variableDetail(environment, item);
    expect(detail.parse(show)).toEqual(show);
    expect(detail.safeParse({ ...show, version: item.version + 1 }).success).toBe(false);
    expect(variableList(prefix ? null : "Production").safeParse(listing).success).toBe(false);

    const request = variables[`${prefix}variable_set_request`];
    const change = { name: item.name, environment, size: item.size };
    const create = variableReceipt({
      ...change,
      version: Number(request.version),
      value: request.value,
    });
    const set = variables[`${prefix}variable_set`];
    expect(create.parse(set)).toEqual(set);
    expect(set.version).toBe(item.version);
    expect(show.value).toBe(request.value);

    const version = Number(variables[`${prefix}variable_delete_request`].version);
    const remove = variableReceipt({ ...change, version, value: null });
    const deleted = variables[`${prefix}variable_deleted`];
    expect(remove.parse(deleted).deleted).toBe(true);
    expect(remove.safeParse({ ...deleted, name: "OTHER" }).success).toBe(false);
  });
}
