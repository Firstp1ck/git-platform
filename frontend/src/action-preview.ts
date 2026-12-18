import { z } from "zod";
import { id } from "./api";
import { workflowPath } from "./action-policy";

// These checks mirror preview() in cli/gp_actions.py, which follows
// definitions.build_preview and validator.py on the server. A preview report
// uses different shapes from a stored policy: pins are {ref, commit} and local
// actions appear as dependencies, so the M9e policy schemas do not apply here.
const sha1 = z.string().regex(/^[0-9a-f]{40}$/);
const sha256 = z.string().regex(/^[0-9a-f]{64}$/);
const objectId = z.string().regex(/^[0-9a-f]{40}(?:[0-9a-f]{24})?$/);
const count = z.number().int().nonnegative().max(Number.MAX_SAFE_INTEGER);
// With the u flag a paired surrogate is one code point, so only lone halves match.
const loneSurrogate = /[\uD800-\uDFFF]/u;
const text = (limit: number, blank = false) =>
  z
    .string()
    .max(limit)
    .refine(
      (value) => (blank || !!value.trim()) && !value.includes("\0") && !loneSurrogate.test(value),
    );
const strings = (limit: number, size = 255) =>
  z
    .array(text(size))
    .max(limit)
    .refine((values) => new Set(values).size === values.length);
const mapping = <T extends z.ZodType>(value: T) =>
  z.record(text(64), value).refine((record) => Object.keys(record).length <= 64);
const nullable = <T extends z.ZodType>(value: T) => value.nullable().optional();

const treeFields = {
  tree_oid: sha1.optional(),
  tree_sha256: sha256.optional(),
  content_tree_sha256: sha256.optional(),
};

const file = z.strictObject({
  file: text(255),
  sha256,
  bytes: count,
  ...treeFields,
});
export type PreviewFile = z.infer<typeof file>;

const dependency = z.discriminatedUnion("kind", [
  z.strictObject({
    file: text(255),
    sha256,
    bytes: count,
    kind: z.literal("local_action"),
    using: nullable(text(64, true)),
    ...treeFields,
  }),
  z.strictObject({
    file: text(255),
    sha256,
    bytes: count,
    kind: z.literal("local_workflow"),
    ...treeFields,
  }),
]);
export type Dependency = z.infer<typeof dependency>;

const remotePin = z.strictObject({
  ref: text(255),
  commit: objectId,
  content_sha256: sha256.optional(),
});
export type RemotePin = z.infer<typeof remotePin>;

// preview.mjs echoes every nonempty runner label, even for unsupported selections.
// validator.py bounds its JSON output to 1 MiB. Each array entry needs at least
// two quotes, one character and a separator (or the closing bracket).
const validatorBytes = 1024 * 1024;
const runnerLabel = text(validatorBytes, true).refine((value) => value.length > 0);
const runnerLabels = z.array(runnerLabel).max(validatorBytes / 4);

const job = z.strictObject({
  file: text(255),
  id: text(255),
  // A runner selection may repeat a label. Keep the list as the server sent it.
  runs_on: z.union([z.null(), runnerLabel, runnerLabels.min(1)]),
  uses: z.union([z.null(), text(1000)]),
});
export type Job = z.infer<typeof job>;

const diagnostic = z.strictObject({
  kind: z.enum(["invalid", "unsupported"]),
  code: text(128),
  reason: text(4000),
  file: nullable(text(1000, true)),
  line: nullable(count),
  column: nullable(count),
  path: nullable(text(1000, true)),
  key: nullable(text(1000, true)),
  capability: nullable(text(1000, true)),
});
export type Diagnostic = z.infer<typeof diagnostic>;

export const changeFields = [
  "files_added",
  "files_removed",
  "files_modified",
  "pins_added",
  "pins_removed",
  "pins_modified",
] as const;
const changes = z.strictObject(
  Object.fromEntries(changeFields.map((key) => [key, strings(256)])) as Record<
    (typeof changeFields)[number],
    ReturnType<typeof strings>
  >,
);

const currentPolicy = z.strictObject({
  id,
  version: id,
  enabled: z.boolean(),
  approval_fingerprint: sha256,
  source_commit: sha1,
  matches_active_approval: z.boolean(),
});

export const previewReport = z
  .strictObject({
    version: z.literal(1),
    // The server always reports false. A preview never implies that a run can start.
    executable: z.literal(false),
    status: z.enum(["valid", "invalid", "unsupported"]),
    path: workflowPath,
    source_commit: sha1,
    root_sha256: z.union([sha256, z.literal("")]),
    graph_sha256: sha256,
    approval_fingerprint: sha256,
    engine_revision: text(64),
    triggers: strings(64, 64),
    runner_pools: runnerLabels.refine((labels) => new Set(labels).size === labels.length),
    max_permissions: mapping(text(16)),
    limits: mapping(count),
    jobs: z.array(job).max(1024),
    files: z
      .array(file)
      .max(256)
      .refine((rows) => new Set(rows.map((row) => row.file)).size === rows.length),
    pins: z
      .array(remotePin)
      .max(256)
      .refine((rows) => new Set(rows.map((row) => row.ref)).size === rows.length),
    local_dependencies: z.array(dependency).max(256),
    diagnostics: z.array(diagnostic).max(1000),
    changed_pins: changes,
    current_policy: currentPolicy.nullable(),
  })
  .refine((report) => {
    const kinds = new Set(report.diagnostics.map((row) => row.kind));
    const status = kinds.has("invalid") ? "invalid" : kinds.size ? "unsupported" : "valid";
    if (report.status !== status) return false;
    // A valid workflow always has its root file and digest in the graph.
    if (status === "valid" && (!report.files.length || !report.root_sha256)) return false;
    const current = report.current_policy;
    // definitions.build_preview derives the match; any other value is a broken report.
    return (
      !current ||
      current.matches_active_approval ===
        (current.enabled &&
          report.status === "valid" &&
          current.approval_fingerprint === report.approval_fingerprint)
    );
  });
export type PreviewReport = z.infer<typeof previewReport>;

/**
 * The response schema for one preview request.
 *
 * A report must describe the requested workflow path, and a commit request
 * must resolve to exactly that commit. Branches and refs may resolve anywhere.
 */
export function previewFor(path: string, ref: string) {
  return previewReport.refine(
    (report) => report.path === path && (!commitRef.test(ref) || report.source_commit === ref),
  );
}

export const commitRef = /^[0-9a-f]{40}$/;
const utf8 = new TextEncoder();

/** Mirrors validator.check_workflow_path: .github/workflows/NAME.yml or .yaml within 255 UTF-8 bytes. */
export function validWorkflowPath(value: string) {
  return (
    utf8.encode(value).length <= 255 &&
    !value.split("/").includes("..") &&
    workflowPath.safeParse(value).success
  );
}

/**
 * Mirrors validation_ref in cli/gp_actions.py: a full lowercase commit, or a
 * branch or full ref name within 255 UTF-8 bytes that Git would accept.
 */
export function validRef(value: string) {
  if (!value || /[\0\r\n]/.test(value) || Array.from(value).length > 255) return false;
  if (commitRef.test(value)) return true;
  return (
    utf8.encode(value).length <= 255 &&
    !/[\x00-\x20\x7f~^:?*[\\]|\.\.|@\{/.test(value) &&
    !value.endsWith(".") &&
    value.split("/").every((part) => part && !part.startsWith(".") && !part.endsWith(".lock"))
  );
}
