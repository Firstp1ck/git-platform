import { expect, test } from "bun:test";
import sample from "../../../wiki/fixtures/actions.json";
import { previewFor, previewReport, validRef, validWorkflowPath } from "../../src/action-preview";

const clone = <T>(value: T): T => structuredClone(value);
const examples = {
  preview: sample.preview,
  preview_initial: sample.preview_initial,
  preview_invalid: sample.preview_invalid,
  preview_unsupported: sample.preview_unsupported,
};

test("shared valid, initial, invalid and unsupported previews parse unchanged", () => {
  for (const [name, example] of Object.entries(examples)) {
    const parsed = previewReport.safeParse(example);
    expect({ name, ok: parsed.success }).toEqual({ name, ok: true });
    expect(parsed.data).toEqual(example as never);
  }
  const changed = previewReport.parse(sample.preview);
  expect(changed.current_policy).toEqual({
    id: 12,
    version: 2,
    enabled: true,
    approval_fingerprint: "f".repeat(64),
    source_commit: "4".repeat(40),
    matches_active_approval: false,
  });
  expect(changed.changed_pins.files_modified).toEqual([".github/actions/greet/action.yml"]);
  expect(changed.files[0]!.tree_oid).toBe("2dc1d35165520f10db77e61a24bd69725c337088");
  expect(previewReport.parse(sample.preview_initial).current_policy).toBeNull();
  const invalid = previewReport.parse(sample.preview_invalid);
  expect(invalid.diagnostics[0]).toMatchObject({
    file: "local/action.yml",
    line: 5,
    column: 9,
  });
  expect(previewReport.parse(sample.preview_unsupported).jobs).toHaveLength(2);
});

test("repeated runner labels, sparse diagnostics and a missing root digest are kept", () => {
  const labels = clone(sample.preview) as any;
  labels.jobs[0].runs_on = ["self-hosted", "linux", "linux"];
  expect(previewReport.parse(labels).jobs[0]!.runs_on).toEqual(["self-hosted", "linux", "linux"]);
  const sparse = clone(sample.preview_unsupported) as any;
  sparse.diagnostics = [{ kind: "unsupported", code: "x", reason: "Only a reason" }];
  sparse.root_sha256 = "";
  expect(previewReport.parse(sparse).diagnostics).toEqual(sparse.diagnostics);
  const nulls = clone(sample.preview_invalid) as any;
  Object.assign(nulls.diagnostics[0], {
    line: null,
    column: null,
    file: null,
    key: "",
  });
  expect(previewReport.safeParse(nulls).success).toBe(true);
});

test("unsupported runner selections retain the validator's labels and diagnostics", () => {
  // The validator echoes the selection even when no pool can run it.
  const example = sample.preview_unsupported;
  for (const selection of [
    Array<string>(65).fill("ubuntu-latest"),
    Array.from({ length: 65 }, (_, i) => "pool" + i),
    "a".repeat(256),
    " ",
  ]) {
    const report = {
      ...example,
      jobs: [{ ...example.jobs[0], id: "build", runs_on: selection }],
      runner_pools: Array.isArray(selection) ? [...new Set(selection)].sort() : [selection],
      diagnostics: [
        {
          file: example.path,
          line: 7,
          column: 14,
          path: "jobs.build.runs-on",
          key: "runs-on",
          kind: "unsupported",
          code: "runner-label",
          reason: "runner selection has no mapped local pool",
          capability: "runner.label",
        },
      ],
    };
    expect(previewReport.parse(report)).toEqual(report as never);
  }
});

test("malformed or inconsistent previews are refused rather than shown partially", () => {
  const bad: ((p: any) => void)[] = [
    (p) => (p.executable = true),
    (p) => (p.version = 2),
    (p) => (p.version = "1"),
    (p) => (p.status = "approved"),
    (p) => (p.status = "invalid"),
    (p) => (p.path = ".github/workflows/nested/ci.yml"),
    (p) => (p.source_commit = "5".repeat(39)),
    (p) => (p.root_sha256 = ""),
    (p) => (p.approval_fingerprint = "F".repeat(64)),
    (p) => (p.extra = true),
    (p) => delete p.local_dependencies,
    (p) => (p.triggers = ["push", "push"]),
    (p) => (p.limits = { depth: -1 }),
    (p) => (p.max_permissions = { contents: 1 }),
    (p) => (p.files = []),
    (p) => p.files.push(clone(p.files[0])),
    (p) => (p.files[0].tree_oid = "xyz"),
    (p) => (p.files[0].owner = "lab"),
    (p) => p.pins.push(clone(p.pins[0])),
    (p) => (p.pins[0].commit = "v4"),
    // A preview pin is {ref, commit}; the stored policy shape is not accepted here.
    (p) => (p.pins[0] = clone(sample.policy.pins[1])),
    (p) => (p.local_dependencies[0].kind = "remote_action"),
    (p) =>
      (p.local_dependencies[0] = {
        ...p.local_dependencies[0],
        kind: "local_workflow",
      }),
    (p) => (p.jobs[0].runs_on = []),
    (p) => (p.jobs[0].runs_on = [""]),
    (p) => (p.runner_pools = ["linux", "linux"]),
    (p) => (p.runner_pools = [""]),
    (p) => (p.jobs[0].runs_on = 3),
    (p) => delete p.jobs[0].uses,
    (p) => (p.jobs[0].id = "a\0b"),
    (p) => (p.jobs[0].id = "\ud800"),
    (p) => (p.diagnostics = [{ kind: "invalid", code: "x" }]),
    (p) => (p.changed_pins.files_added = ["a", "a"]),
    (p) => delete p.changed_pins.pins_modified,
    (p) => (p.current_policy.matches_active_approval = true),
    (p) => (p.current_policy.version = 0),
    (p) => (p.current_policy.extra = 1),
    (p) => (p.current_policy = {}),
  ];
  for (const [index, change] of bad.entries()) {
    const copy = clone(sample.preview);
    change(copy);
    expect({ index, ok: previewReport.safeParse(copy).success }).toEqual({
      index,
      ok: false,
    });
  }
  const unsupported = clone(sample.preview_unsupported) as any;
  unsupported.diagnostics = [];
  expect(previewReport.safeParse(unsupported).success).toBe(false);
});

test("an active approval matches only an enabled policy with the same valid fingerprint", () => {
  const matching = clone(sample.preview) as any;
  matching.current_policy.approval_fingerprint = matching.approval_fingerprint;
  expect(previewReport.safeParse(matching).success).toBe(false);
  matching.current_policy.matches_active_approval = true;
  expect(previewReport.safeParse(matching).success).toBe(true);
  matching.current_policy.enabled = false;
  expect(previewReport.safeParse(matching).success).toBe(false);
  const invalid = clone(sample.preview_invalid) as any;
  invalid.current_policy = { ...matching.current_policy, enabled: true };
  invalid.current_policy.approval_fingerprint = invalid.approval_fingerprint;
  expect(previewReport.safeParse(invalid).success).toBe(false);
  invalid.current_policy.matches_active_approval = false;
  expect(previewReport.safeParse(invalid).success).toBe(true);
});

test("a preview must answer the requested path and pinned commit", () => {
  const path = sample.preview.path;
  expect(previewFor(path, "main").safeParse(sample.preview).success).toBe(true);
  expect(previewFor(path, "refs/tags/v1").safeParse(sample.preview).success).toBe(true);
  expect(previewFor(path, "5".repeat(40)).safeParse(sample.preview).success).toBe(true);
  expect(previewFor(path, "4".repeat(40)).safeParse(sample.preview).success).toBe(false);
  expect(previewFor(".github/workflows/other.yml", "main").safeParse(sample.preview).success).toBe(
    false,
  );
});

test("workflow paths follow the server's pattern and 255-byte limit", () => {
  expect(validWorkflowPath(".github/workflows/ci.yml")).toBe(true);
  expect(validWorkflowPath(".github/workflows/ci.yaml")).toBe(true);
  expect(validWorkflowPath(".github/workflows/🌿.yml")).toBe(true);
  for (const bad of [
    "",
    "ci.yml",
    ".github/workflows/ci.json",
    ".github/workflows/a/b.yml",
    ".github/workflows/$x.yml",
    ".github/workflows/a@b.yml",
    ".github/workflows/a\\b.yml",
  ])
    expect({ bad, ok: validWorkflowPath(bad) }).toEqual({ bad, ok: false });
  const prefix = ".github/workflows/";
  // 233 + 18 + 4 = 255 bytes is the largest accepted path.
  expect(validWorkflowPath(prefix + "a".repeat(233) + ".yml")).toBe(true);
  expect(validWorkflowPath(prefix + "a".repeat(234) + ".yml")).toBe(false);
  // Fewer than 255 characters but more than 255 UTF-8 bytes.
  expect(validWorkflowPath(prefix + "é".repeat(117) + ".yml")).toBe(false);
  expect(validWorkflowPath(prefix + "é".repeat(116) + ".yml")).toBe(true);
});

test("refs accept a branch, full ref or exact commit and refuse names Git would reject", () => {
  for (const ok of ["main", "feature/x", "refs/heads/main", "refs/tags/v1.0", "a".repeat(40)])
    expect({ ok, valid: validRef(ok) }).toEqual({ ok, valid: true });
  for (const bad of [
    "",
    "has space",
    "a..b",
    "a~1",
    "a^",
    "a:b",
    "x?",
    "x*",
    "x[",
    "a\\b",
    "x@{1}",
    "end.",
    ".hidden",
    "a//b",
    "/lead",
    "x.lock",
    "line\nbreak",
    "é".repeat(128),
  ])
    expect({ bad, valid: validRef(bad) }).toEqual({ bad, valid: false });
});
