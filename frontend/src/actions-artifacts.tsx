import { useContext, useLayoutEffect, useRef, useState } from "react";
import { Link, useLocation } from "react-router";
import { ChevronRight } from "lucide-react";
import { Access, Failure, request, useRead } from "./api";
import { runArtifacts, expired, matches, type Artifact } from "./action-artifacts";
import { eligible } from "./action-promote";
import { words, type Run } from "./action-runs";
import { canVerify, receive, transferLimit, unavailable } from "./transfer";
import { CopyValue, Loading, Timestamp } from "./ui";

const pageSize = 10;

export function RunArtifacts({ api, run, writer }: { api: string; run: Run; writer: boolean }) {
  const { generation } = useContext(Access);
  const { key } = useLocation();
  const [open, setOpen] = useState(false);
  const [revision, refresh] = useState(0);
  return (
    <section className="panel action-preview policy-path" aria-label="Artifacts">
      <button
        className="disclosure"
        aria-expanded={open}
        aria-controls="run-artifacts"
        onClick={() => setOpen(!open)}
      >
        <ChevronRight aria-hidden="true" />
        Artifacts
      </button>
      {open && (
        <div id="run-artifacts" className="stack pad">
          <div className="row">
            <span>All attempts · Reused jobs keep their original artifacts.</span>
            <button className="push" onClick={() => refresh((n) => n + 1)}>
              Refresh artifacts
            </button>
          </div>
          <Listing
            key={[key, generation, api, revision].join(":")}
            path={api + "/artifacts"}
            run={run}
            writer={writer}
          />
        </div>
      )}
    </section>
  );
}

function Listing({ path, run, writer }: { path: string; run: Run; writer: boolean }) {
  const { data, error } = useRead(path, runArtifacts);
  const [page, setPage] = useState(0);
  const [selected, select] = useState<number>();
  const [elapsed, mark] = useState(() => new Set<number>());
  if (error)
    return (
      <p role="alert">
        {error.status === 404
          ? "Artifacts unavailable. Check the run ID or server support."
          : error.code === "bad_response"
            ? "The server returned an invalid artifact list."
            : "Could not load artifacts. Refresh artifacts to try again."}
      </p>
    );
  if (!data) return <Loading>Loading artifacts</Loading>;
  if (!data.items.length) return <p role="status">No artifacts recorded for this run.</p>;
  if (data.items.some((row) => row.attempt_number > run.attempt_count))
    return <p role="alert">The attempt history changed. Refresh the run.</p>;
  const pages = Math.ceil(data.items.length / pageSize);
  return (
    <>
      {run.status !== "succeeded" && (
        <p className="notice">
          The latest attempt must succeed before downloads are available. Current state:{" "}
          {words(run.status)}.
        </p>
      )}
      {pages > 1 && (
        <div className="row">
          <button disabled={!page || selected !== undefined} onClick={() => setPage(page - 1)}>
            Previous artifacts
          </button>
          <span role="status">
            Page {page + 1} of {pages}
          </span>
          <button
            disabled={page + 1 === pages || selected !== undefined}
            onClick={() => setPage(page + 1)}
          >
            Next artifacts
          </button>
        </div>
      )}
      <ol className="policy-list">
        {data.items.slice(page * pageSize, (page + 1) * pageSize).map((row) => {
          const stale = elapsed.has(row.id) || row.expired;
          return (
            <li key={row.id} className="stack tight" aria-labelledby={"artifact-" + row.id}>
              <h3 id={"artifact-" + row.id}>
                #{row.id} · <bdi>{row.name}</bdi>
              </h3>
              <span>
                Attempt {row.attempt_number} · Job <code>{row.job}</code> · {words(row.job_status)}{" "}
                · {row.size.toLocaleString()} {row.size === 1 ? "byte" : "bytes"}
              </span>
              <div className="row">
                SHA-256 <CopyValue label={"SHA-256 for artifact " + row.id} value={row.sha256} />
              </div>
              <span className="subtle">
                {stale ? "Expired" : "Expires"} <Timestamp date={row.expires_at} /> ·{" "}
                {!stale && row.promotable ? "Promotable" : "Not promotable"}
              </span>
              {writer && !stale && eligible(run, row) && (
                <div className="row">
                  <Link to={path + "/" + row.id + "/promote"}>Add to release</Link>
                </div>
              )}
              {!stale && (
                <Availability
                  row={row}
                  path={path}
                  passed={run.status === "succeeded"}
                  busy={selected !== undefined && selected !== row.id}
                  select={select}
                  expire={() => {
                    mark((old) => new Set(old).add(row.id));
                    select((id) => (id === row.id ? undefined : id));
                  }}
                />
              )}
            </li>
          );
        })}
      </ol>
    </>
  );
}

type Props = {
  row: Artifact;
  path: string;
  passed: boolean;
  busy: boolean;
  select: (id?: number) => void;
  expire: () => void;
};

function Availability({ row, path, passed, busy, select, expire }: Props) {
  const { fail } = useContext(Access);
  const active = useRef<AbortController | null>(null);
  const owned = useRef("");
  const ready = useRef<HTMLAnchorElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const [url, setUrl] = useState("");
  const [progress, setProgress] = useState("");
  const [problem, setProblem] = useState("");
  function release() {
    active.current?.abort();
    active.current = null;
    if (owned.current) URL.revokeObjectURL(owned.current);
    owned.current = "";
  }
  useLayoutEffect(() => {
    if (url) ready.current?.focus();
  }, [url]);
  useLayoutEffect(() => release, []);
  useLayoutEffect(() => {
    let timer: number;
    function check() {
      const remaining = Date.parse(row.expires_at) - Date.now();
      if (remaining <= 0) return expire();
      timer = window.setTimeout(check, Math.min(remaining, 2147483647));
    }
    check();
    return () => window.clearTimeout(timer);
  }, [row, expire]);
  function cancel() {
    release();
    setProgress("");
    setUrl("");
    select();
    requestAnimationFrame(() => trigger.current?.focus());
  }
  async function start() {
    if (busy || active.current) return;
    if (expired(row)) return expire();
    select(row.id);
    const controller = new AbortController();
    active.current = controller;
    const timeout = AbortSignal.timeout(transferLimit);
    const signal = AbortSignal.any([timeout, controller.signal]);
    setProblem("");
    setProgress("Receiving file…");
    try {
      const bytes = await receive(path + "/" + row.id + "/content", row, signal, () => {
        if (!signal.aborted) setProgress("Verifying size and SHA-256…");
      });
      signal.throwIfAborted();
      setProgress("Checking access and artifact details…");
      const fresh = await request(path, runArtifacts, { signal });
      signal.throwIfAborted();
      const current = fresh.items.find((item) => item.id === row.id);
      if (expired(row) || (current && expired(current))) return expire();
      if (!current || !matches(row, current))
        throw new Failure(
          "changed",
          "Artifact details changed. Refresh artifacts before trying again.",
        );
      owned.current = URL.createObjectURL(new Blob([bytes], { type: "application/octet-stream" }));
      setUrl(owned.current);
    } catch (error) {
      if (controller.signal.aborted) return;
      if (error instanceof Failure) {
        fail(error);
        if (error.status === 410 && error.code === "artifact_expired") return expire();
      }
      setProblem(message(error, timeout.aborted));
      select();
    } finally {
      if (active.current === controller) {
        active.current = null;
        setProgress("");
      }
    }
  }
  if (!passed) return null;
  if (row.job_status !== "succeeded")
    return <span>Only successful jobs can provide downloads.</span>;
  if (!canVerify()) return <p className="notice">{unavailable}</p>;
  return (
    <div className="row">
      {url ? (
        <>
          <span role="status">Size and SHA-256 verified.</span>
          <a
            ref={ready}
            className="button primary"
            href={url}
            download={"artifact-" + row.id}
            onClick={(event) => {
              if (expired(row)) {
                event.preventDefault();
                expire();
              }
            }}
          >
            Download artifact-{row.id}
          </a>
          <button onClick={cancel}>Dismiss</button>
        </>
      ) : progress ? (
        <>
          <span role="status">{progress}</span>
          <button autoFocus onClick={cancel}>
            Cancel transfer
          </button>
        </>
      ) : (
        <>
          <button ref={trigger} disabled={busy} onClick={start}>
            Verify download
          </button>
          {problem && <span role="alert">{problem}</span>}
        </>
      )}
    </div>
  );
}

function message(error: unknown, timedOut: boolean) {
  if (timedOut) return "Verification timed out. No file was saved.";
  if (error instanceof Failure) {
    if (error.status === 404)
      return "Artifact not found. Check server support or refresh artifacts.";
    if (error.status === 409 && error.code === "artifact_not_downloadable")
      return "This artifact is not eligible for download. Check for a newer output or refresh the run.";
    if (error.code === "bad_response") return "The server returned an invalid artifact list.";
    if (!error.status && (error.code === "digest_mismatch" || error.code === "changed"))
      return error.message;
  }
  return "Could not verify the download. No file was saved.";
}
