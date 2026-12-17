"use strict";
// Local test double, not actions/upload-artifact. It uploads one workspace file as a one-entry
// ZIP archive through the artifact v4 RPCs, so the scheduler test can move real bytes through the
// artifact store. A copy of the exact archive it sends stays in the workspace for the test's
// trusted observer; nothing here decides whether the transfer was correct.
const crypto = require("crypto");
const fs = require("fs");
const path = require("path");
const zlib = require("zlib");

const COPY_DIR = ".local-test-double";

function fail(message) {
  console.log(`::error::local upload double: ${message}`);
  process.exit(1);
}

function jobIds(token) {
  const claims = JSON.parse(Buffer.from(token.split(".")[1], "base64url").toString("utf8"));
  const [, run, job] = String(claims.scp || "").split(":");
  if (!/^\d+$/.test(run || "") || !/^\d+$/.test(job || "")) fail("runtime token names no run and job");
  return { workflow_run_backend_id: run, workflow_job_run_backend_id: job };
}

async function rpc(method, body, token) {
  const url = new URL(`/twirp/github.actions.results.api.v1.ArtifactService/${method}`, process.env.ACTIONS_RESULTS_URL);
  const resp = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
    body: JSON.stringify(body),
  });
  if (!resp.ok) fail(`${method} returned ${resp.status}`);
  return resp.json();
}

// A ZIP archive with one deflated entry, a fixed 1980-01-01 timestamp and no extra fields.
function zipOne(entryName, data) {
  const name = Buffer.from(entryName, "utf8");
  const packed = zlib.deflateRawSync(data);
  const crc = zlib.crc32(data);
  const local = Buffer.alloc(30);
  local.writeUInt32LE(0x04034b50, 0);
  local.writeUInt16LE(20, 4);
  local.writeUInt16LE(0x0800, 6);
  local.writeUInt16LE(8, 8);
  local.writeUInt16LE(0, 10);
  local.writeUInt16LE(33, 12);
  local.writeUInt32LE(crc, 14);
  local.writeUInt32LE(packed.length, 18);
  local.writeUInt32LE(data.length, 22);
  local.writeUInt16LE(name.length, 26);
  local.writeUInt16LE(0, 28);
  const central = Buffer.alloc(46);
  central.writeUInt32LE(0x02014b50, 0);
  central.writeUInt16LE(20, 4);
  central.writeUInt16LE(20, 6);
  central.writeUInt16LE(0x0800, 8);
  central.writeUInt16LE(8, 10);
  central.writeUInt16LE(0, 12);
  central.writeUInt16LE(33, 14);
  central.writeUInt32LE(crc, 16);
  central.writeUInt32LE(packed.length, 20);
  central.writeUInt32LE(data.length, 24);
  central.writeUInt16LE(name.length, 28);
  central.writeUInt32LE(0, 42);
  const centralOffset = local.length + name.length + packed.length;
  const end = Buffer.alloc(22);
  end.writeUInt32LE(0x06054b50, 0);
  end.writeUInt16LE(1, 8);
  end.writeUInt16LE(1, 10);
  end.writeUInt32LE(central.length + name.length, 12);
  end.writeUInt32LE(centralOffset, 16);
  return Buffer.concat([local, name, packed, central, name, end]);
}

(async () => {
  const name = process.env.INPUT_NAME || "";
  const source = process.env.INPUT_PATH || "";
  if (!/^[A-Za-z0-9._-]+$/.test(name)) fail("name must be a plain artifact name");
  if (!/^[A-Za-z0-9._-]+$/.test(source) || source === "." || source === "..") fail("path must name one workspace file");
  const workspace = process.env.GITHUB_WORKSPACE || process.cwd();
  const file = path.join(workspace, source);
  if (!fs.lstatSync(file).isFile()) fail("path is not a regular file");

  const body = zipOne(source, fs.readFileSync(file));
  const digest = crypto.createHash("sha256").update(body).digest("hex");
  fs.mkdirSync(path.join(workspace, COPY_DIR), { recursive: true });
  fs.writeFileSync(path.join(workspace, COPY_DIR, "upload.zip"), body);

  const token = process.env.ACTIONS_RUNTIME_TOKEN || "";
  const ids = jobIds(token);
  const created = await rpc("CreateArtifact", { ...ids, name, version: 4 }, token);
  const put = await fetch(created.signed_upload_url, { method: "PUT", headers: { "x-ms-blob-type": "BlockBlob" }, body });
  if (put.status !== 201) fail(`blob upload returned ${put.status}`);
  const finalized = await rpc("FinalizeArtifact", { ...ids, name, size: String(body.length), hash: `sha256:${digest}` }, token);
  fs.appendFileSync(process.env.GITHUB_OUTPUT, `artifact-id=${finalized.artifact_id}\nartifact-digest=sha256:${digest}\n`);
  console.log(`local upload double: ${name} id=${finalized.artifact_id} size=${body.length}`);
})().catch((err) => fail(err.message));
