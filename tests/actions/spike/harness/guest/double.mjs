// Guest-local recording double for actions.localhost.
//
// Usage: node double.mjs <port> <log.jsonl> [state-dir]
//
// Answers the run-service job completion, the launch service's action
// download lookup, artifact v4/v5 Twirp calls with blob storage, and cache v2
// Twirp calls. Every request is appended to the log with method, path, a
// header subset, body size and SHA-256, and the response status. Unknown
// routes get 404 and are recorded as missing endpoints. It runs inside the
// guest, so its log is guest telemetry, never independent evidence.
import { createServer } from "node:http";
import { appendFileSync, mkdirSync, readFileSync, writeFileSync, existsSync, readdirSync } from "node:fs";
import { createHash } from "node:crypto";
import { spawnSync } from "node:child_process";
import { join } from "node:path";

const [port, logPath, stateDir = "/tmp/double-state"] = process.argv.slice(2);
mkdirSync(join(stateDir, "blobs"), { recursive: true });
const origin = `http://actions.localhost:${port}`;
let seq = 0;

const statePath = join(stateDir, "state.json");
const state = existsSync(statePath)
  ? JSON.parse(readFileSync(statePath, "utf8"))
  : { artifacts: [], caches: [], nextId: 1 };
const save = () => writeFileSync(statePath, JSON.stringify(state, null, 1));

function log(entry) {
  appendFileSync(logPath, JSON.stringify({ seq: ++seq, t: Date.now(), ...entry }) + "\n");
}

const json = (res, status, body) => {
  res.writeHead(status, { "content-type": "application/json" });
  res.end(JSON.stringify(body));
};

// Action tarballs served from /mnt/actions/<owner>/<repo>/<sha>.tar.gz.
// Reviewed tag-to-commit pins (manifest action_pins). Anything else stays
// unresolved, so the runner fails the job before running the step.
const REVIEWED = {
  "actions/upload-artifact@v4": "ea165f8d65b6e75b540449e92b4886f43607fa02",
  "actions/download-artifact@v5": "634f93cb2916e3fdff6788551b99b062d0335ce0",
};
function launchResolve(body) {
  const infos = {};
  for (const a of body.actions ?? []) {
    const key = `${a.action}@${a.version}`;
    const sha = REVIEWED[key] ?? (/^[0-9a-f]{40}$/.test(a.version) ? a.version : null);
    if (!sha) continue;
    const file = `/mnt/actions/${a.action}/${sha}.tar.gz`;
    if (!existsSync(file)) continue;
    infos[key] = {
      name: a.action, resolved_name: a.action, resolved_sha: sha, version: a.version,
      tar_url: `${origin}/actions-tarball/${a.action}/${sha}.tar.gz`,
      zip_url: `${origin}/actions-zipball/${a.action}/${sha}.zip`,
      authentication: null,
    };
  }
  return { actions: infos };
}

function twirp(service, method, body, auth) {
  if (service === "github.actions.results.api.v1.ArtifactService") {
    switch (method) {
      case "CreateArtifact": {
        const id = String(state.nextId++);
        state.artifacts.push({ id, name: body.name, run: body.workflow_run_backend_id, job: body.workflow_job_run_backend_id, finalized: false, size: 0, auth });
        save();
        return [200, { ok: true, signed_upload_url: `${origin}/blob/artifact-${id}?sig=m0` }];
      }
      case "FinalizeArtifact": {
        const a = state.artifacts.find((x) => x.name === body.name && x.run === body.workflow_run_backend_id && !x.finalized);
        if (!a) return [404, { code: "not_found", msg: "artifact not found" }];
        a.finalized = true; a.size = Number(body.size); a.hash = body.hash ?? null; save();
        return [200, { ok: true, artifact_id: a.id }];
      }
      case "ListArtifacts": {
        let list = state.artifacts.filter((a) => a.finalized && a.run === body.workflow_run_backend_id);
        const wrapped = (v) => (v && typeof v === "object" ? v.value : v);
        if (wrapped(body.name_filter)) list = list.filter((a) => a.name === wrapped(body.name_filter));
        if (wrapped(body.id_filter)) list = list.filter((a) => a.id === String(wrapped(body.id_filter)));
        return [200, { artifacts: list.map((a) => ({ workflow_run_backend_id: a.run, workflow_job_run_backend_id: a.job, database_id: a.id, name: a.name, size: String(a.size), created_at: "2026-12-13T00:00:00Z", digest: a.hash ?? undefined })) }];
      }
      case "GetSignedArtifactURL": {
        const a = state.artifacts.find((x) => x.finalized && x.name === body.name && x.run === body.workflow_run_backend_id);
        if (!a) return [404, { code: "not_found", msg: "artifact not found" }];
        return [200, { signed_url: `${origin}/blob/artifact-${a.id}?sig=m0` }];
      }
    }
  }
  if (service === "github.actions.results.api.v1.CacheService") {
    switch (method) {
      case "GetCacheEntryDownloadURL": {
        const keys = [body.key, ...(body.restore_keys ?? [])];
        for (const [i, k] of keys.entries()) {
          const hit = state.caches.filter((c) => c.finalized && c.version === body.version && (i === 0 ? c.key === k : c.key.startsWith(k))).pop();
          if (hit) return [200, { ok: true, signed_download_url: `${origin}/blob/cache-${hit.id}?sig=m0`, matched_key: hit.key }];
        }
        return [200, { ok: false, signed_download_url: "", matched_key: "" }];
      }
      case "CreateCacheEntry": {
        if (state.caches.some((c) => c.key === body.key && c.version === body.version)) return [409, { code: "already_exists", msg: "cache entry exists" }];
        const id = String(state.nextId++);
        state.caches.push({ id, key: body.key, version: body.version, finalized: false });
        save();
        return [200, { ok: true, signed_upload_url: `${origin}/blob/cache-${id}?sig=m0` }];
      }
      case "FinalizeCacheEntryUpload": {
        const c = state.caches.find((x) => x.key === body.key && x.version === body.version && !x.finalized);
        if (!c) return [404, { code: "not_found", msg: "cache entry not found" }];
        c.finalized = true; c.size = Number(body.size_bytes); save();
        return [200, { ok: true, entry_id: c.id }];
      }
    }
  }
  return null;
}

// Azure block blob subset used by @azure/storage-blob: Put Block, Put Block
// List and Put Blob for uploads, and GET with optional range for downloads.
function blob(req, res, url, data) {
  const name = url.pathname.slice("/blob/".length).replace(/[^a-z0-9-]/g, "");
  const file = join(stateDir, "blobs", name);
  const comp = url.searchParams.get("comp");
  if (req.method === "PUT" && comp === "block") {
    writeFileSync(`${file}.block.${Buffer.from(url.searchParams.get("blockid"), "base64").toString("hex")}`, data);
    res.writeHead(201); res.end(); return 201;
  }
  if (req.method === "PUT" && comp === "blocklist") {
    const ids = [...data.toString().matchAll(/<(?:Latest|Uncommitted|Committed)>([^<]+)</g)].map((m) => Buffer.from(m[1], "base64").toString("hex"));
    writeFileSync(file, Buffer.concat(ids.map((id) => readFileSync(`${file}.block.${id}`))));
    res.writeHead(201); res.end(); return 201;
  }
  if (req.method === "PUT") { writeFileSync(file, data); res.writeHead(201); res.end(); return 201; }
  if (req.method === "GET" || req.method === "HEAD") {
    if (!existsSync(file)) { res.writeHead(404); res.end(); return 404; }
    const content = readFileSync(file);
    res.writeHead(200, { "content-length": content.length, "content-type": "application/octet-stream", "x-ms-blob-type": "BlockBlob" });
    res.end(req.method === "GET" ? content : undefined);
    return 200;
  }
  res.writeHead(405); res.end(); return 405;
}

// Smart-HTTP fetch through git http-backend for repos in /tmp/git-repos.
function gitBackend(req, res, url, data) {
  const m = url.pathname.match(/^\/([^/]+)\/([^/]+?)(?:\.git)?\/(info\/refs|git-upload-pack)$/);
  if (!m) return undefined;
  if (!existsSync(`/tmp/git-repos/${m[1]}/${m[2]}.git`)) return undefined;
  const out = spawnSync("/usr/lib/git-core/git-http-backend", [], {
    input: data, maxBuffer: 256 << 20, timeout: 30000,
    env: { GIT_PROJECT_ROOT: "/tmp/git-repos", GIT_HTTP_EXPORT_ALL: "1", REQUEST_METHOD: req.method,
      PATH_INFO: `/${m[1]}/${m[2]}.git/${m[3]}`, QUERY_STRING: url.search.slice(1),
      CONTENT_TYPE: req.headers["content-type"] ?? "", CONTENT_LENGTH: String(data.length),
      GIT_PROTOCOL: req.headers["git-protocol"] ?? "", HTTP_GIT_PROTOCOL: req.headers["git-protocol"] ?? "",
      REMOTE_ADDR: "127.0.0.1", PATH: "/usr/bin" },
  });
  const raw = out.stdout ?? Buffer.alloc(0);
  const split = raw.indexOf("\r\n\r\n");
  const headerText = raw.subarray(0, split).toString();
  const headers = {};
  let status = 200;
  for (const line of headerText.split("\r\n")) {
    const [k, ...v] = line.split(":");
    if (k.toLowerCase() === "status") status = Number(v.join(":").trim().split(" ")[0]);
    else if (k) headers[k] = v.join(":").trim();
  }
  res.writeHead(status, headers);
  res.end(raw.subarray(split + 4));
  return status;
}

createServer((req, res) => {
  const chunks = [];
  req.on("data", (c) => chunks.push(c));
  req.on("end", () => {
    const data = Buffer.concat(chunks);
    const url = new URL(req.url, origin);
    const entry = {
      method: req.method, path: url.pathname, query: url.search,
      host: req.headers.host, auth: req.headers.authorization ? req.headers.authorization.split(" ")[0] : null,
      ua: req.headers["user-agent"] ?? null, bytes: data.length,
      sha256: createHash("sha256").update(data).digest("hex"),
    };
    let status;
    let body = null;
    try { body = data.length && /json/.test(req.headers["content-type"] ?? "") ? JSON.parse(data) : null; } catch { body = null; }
    const tw = url.pathname.match(/^\/twirp\/([^/]+)\/([^/]+)$/);
    if (tw) {
      entry.twirp = `${tw[1]}/${tw[2]}`;
      entry.request = body;
      const result = twirp(tw[1], tw[2], body ?? {}, entry.auth);
      if (result) { [status] = result; entry.response = result[1]; json(res, ...result); }
    } else if (url.pathname === "/run/completejob" && req.method === "POST") {
      entry.request = body; status = 200; json(res, 200, {});
    } else if (url.pathname === "/run/renewjob" && req.method === "POST") {
      status = 200; json(res, 200, { lockedUntil: "2099-01-01T00:00:00Z" });
    } else if (/^\/actions\/build\/[^/]+\/jobs\/[^/]+\/runnerresolve\/actions$/.test(url.pathname) && req.method === "POST") {
      entry.request = body; const r = launchResolve(body ?? {}); entry.response = r; status = 200; json(res, 200, r);
    } else if (url.pathname.startsWith("/actions-tarball/")) {
      const file = `/mnt/actions/${url.pathname.slice("/actions-tarball/".length)}`;
      if (existsSync(file)) { const c = readFileSync(file); res.writeHead(200, { "content-type": "application/gzip", "content-length": c.length }); res.end(c); status = 200; }
    } else if (url.pathname.startsWith("/blob/")) {
      status = blob(req, res, url, data);
    } else {
      status = gitBackend(req, res, url, data);
      if (status !== undefined) entry.git = true;
    }
    if (status === undefined) {
      entry.missing = true; status = 404; json(res, 404, { message: "M0 double: endpoint not implemented" });
    }
    entry.status = status;
    log(entry);
  });
}).listen(Number(port), "127.0.0.1", () => log({ event: "listening", port: Number(port) }));
