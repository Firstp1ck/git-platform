"use strict";
// Local test double, not actions/download-artifact. It lists one artifact by name, downloads it
// through the signed URL, checks the archive against the listed digest and extracts its entries
// into the workspace. A copy of the exact archive it received stays in the workspace for the
// test's trusted observer; nothing here decides whether the transfer was correct.
const crypto = require("crypto");
const fs = require("fs");
const path = require("path");
const zlib = require("zlib");

const COPY_DIR = ".local-test-double";

function fail(message) {
  console.log(`::error::local download double: ${message}`);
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

// Entries from the central directory; refuses encrypted, unknown-method and unsafe entries.
function unzip(archive) {
  const endAt = archive.lastIndexOf(Buffer.from([0x50, 0x4b, 0x05, 0x06]));
  if (endAt < 0 || archive.length - endAt < 22) fail("archive has no end record");
  const count = archive.readUInt16LE(endAt + 10);
  let at = archive.readUInt32LE(endAt + 16);
  const entries = [];
  for (let i = 0; i < count; i += 1) {
    if (archive.readUInt32LE(at) !== 0x02014b50) fail("bad central directory entry");
    const flags = archive.readUInt16LE(at + 8);
    const method = archive.readUInt16LE(at + 10);
    const crc = archive.readUInt32LE(at + 16);
    const packedSize = archive.readUInt32LE(at + 20);
    const size = archive.readUInt32LE(at + 24);
    const nameLength = archive.readUInt16LE(at + 28);
    const extraLength = archive.readUInt16LE(at + 30);
    const commentLength = archive.readUInt16LE(at + 32);
    const localAt = archive.readUInt32LE(at + 42);
    const name = archive.subarray(at + 46, at + 46 + nameLength).toString("utf8");
    at += 46 + nameLength + extraLength + commentLength;
    if (flags & 0x1) fail("encrypted entry");
    if (name.endsWith("/")) continue;
    const parts = name.split("/");
    if (name.startsWith("/") || parts.some((p) => p === "" || p === "." || p === "..")) fail("unsafe entry name");
    if (archive.readUInt32LE(localAt) !== 0x04034b50) fail("bad local header");
    const dataAt = localAt + 30 + archive.readUInt16LE(localAt + 26) + archive.readUInt16LE(localAt + 28);
    const packed = archive.subarray(dataAt, dataAt + packedSize);
    let data;
    if (method === 0) data = Buffer.from(packed);
    else if (method === 8) data = zlib.inflateRawSync(packed);
    else fail(`unsupported compression method ${method}`);
    if (data.length !== size || zlib.crc32(data) !== crc) fail("entry does not match its recorded size and CRC");
    entries.push({ name, data });
  }
  return entries;
}

(async () => {
  const name = process.env.INPUT_NAME || "";
  if (!/^[A-Za-z0-9._-]+$/.test(name)) fail("name must be a plain artifact name");
  const workspace = process.env.GITHUB_WORKSPACE || process.cwd();
  const token = process.env.ACTIONS_RUNTIME_TOKEN || "";
  const ids = jobIds(token);

  const listed = await rpc("ListArtifacts", { ...ids, name_filter: name }, token);
  if (!Array.isArray(listed.artifacts) || listed.artifacts.length !== 1) fail(`expected one artifact named ${name}`);
  const entry = listed.artifacts[0];
  const signed = await rpc("GetSignedArtifactURL", {
    workflow_run_backend_id: entry.workflow_run_backend_id,
    workflow_job_run_backend_id: entry.workflow_job_run_backend_id,
    name,
  }, token);
  const resp = await fetch(signed.signed_url);
  if (resp.status !== 200) fail(`blob download returned ${resp.status}`);
  const archive = Buffer.from(await resp.arrayBuffer());
  const digest = `sha256:${crypto.createHash("sha256").update(archive).digest("hex")}`;
  if (digest !== entry.digest) fail("downloaded archive does not match the listed digest");

  fs.mkdirSync(path.join(workspace, COPY_DIR), { recursive: true });
  fs.writeFileSync(path.join(workspace, COPY_DIR, "download.zip"), archive);
  for (const { name: rel, data } of unzip(archive)) {
    const target = path.join(workspace, rel);
    fs.mkdirSync(path.dirname(target), { recursive: true });
    fs.writeFileSync(target, data);
  }
  fs.appendFileSync(process.env.GITHUB_OUTPUT, `download-path=${workspace}\n`);
  console.log(`local download double: ${name} id=${entry.database_id} size=${archive.length}`);
})().catch((err) => fail(err.message));
