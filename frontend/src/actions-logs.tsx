import { useContext, useMemo, useRef, useState } from "react";
import { Link, useParams, useSearchParams } from "react-router";
import { Access, useRead, type Failure, type Repo } from "./api";
import { cursor, validLogId } from "./routes";
import { Loading, Missing, Timestamp } from "./ui";
import { Refresh } from "./actions";
import {
  jobLog,
  logPage,
  logPart,
  pageSize,
  partSize,
  type JobLog,
  type LogLine,
} from "./action-logs";
import "./actions-logs.css";

export function ActionLogPage({ repo }: { repo: Repo }) {
  const { id, runId, jobId } = useParams();
  const { user, checking } = useContext(Access);
  if (
    !id ||
    !validLogId(id) ||
    Number(id) !== repo.id ||
    !runId ||
    !validLogId(runId) ||
    !jobId ||
    !validLogId(jobId)
  )
    return <Missing />;
  const path = "/repos/" + id + "/actions/runs/" + runId;
  return (
    <div className="automation action-policies action-log stack">
      <LogHeader path={path} runId={runId} jobId={jobId} />
      {!checking && (
        <LogRead
          key={user + "/" + path + "/" + jobId}
          path={path}
          run={Number(runId)}
          job={Number(jobId)}
        />
      )}
    </div>
  );
}

function LogHeader({ path, runId, jobId }: { path: string; runId: string; jobId: string }) {
  const [params] = useSearchParams();
  const before = cursor(params);
  return (
    <>
      <div className="row">
        <Link to={path + (before ? "?before=" + before : "")}>Back to run</Link>
        <Refresh className="push" label="Refresh log" />
      </div>
      <h1>Job {jobId} log</h1>
      <p className="hint">Actions run ID {runId}</p>
    </>
  );
}

function errorMessage(error: Failure) {
  switch (error.status) {
    case 404:
      return "Run or job not found in the latest attempt. Open the run to check the job ID.";
    case 409:
      return "Log unavailable. The job may still be waiting for publication.";
    case 410:
      return "This job log has expired.";
    case 401:
    case 403:
      return "Access to this job log was denied.";
  }
  return error.code === "bad_response"
    ? "The server returned an invalid job log. No lines are shown."
    : "Could not load the job log. Try again later.";
}

function LogRead({ path, run, job }: { path: string; run: number; job: number }) {
  const schema = useMemo(() => jobLog(run, job), [run, job]);
  const { data, error, retry } = useRead(path + "/logs?job=" + job, schema);
  if (error)
    return (
      <div role="alert" className="row">
        {errorMessage(error)}
        <button onClick={retry}>Retry</button>
      </div>
    );
  if (!data) return <Loading>Loading job log</Loading>;
  return (
    <section className="panel pad stack" aria-label="Published log">
      <div className="row">
        <strong>Attempt {data.attempt_number}</strong>
        <span>
          Published <Timestamp date={data.published_at} />
        </span>
        <span>
          {data.expires_at ? (
            <>
              Expires <Timestamp date={data.expires_at} />
            </>
          ) : (
            "No expiry recorded"
          )}
        </span>
      </div>
      {data.truncated && (
        <p className="notice">
          The server truncated this log at the job’s byte limit. Later output is unavailable.
        </p>
      )}
      {data.chunks.length ? <Reader log={data} /> : <p>No log output was recorded for this job.</p>}
    </section>
  );
}

function Reader({ log }: { log: JobLog }) {
  const field = useRef<HTMLTextAreaElement>(null);
  const [draft, setDraft] = useState("");
  const [context, setContext] = useState(2);
  const [error, setError] = useState(false);
  const [search, setSearch] = useState({ needle: "", context: 2, revision: 0 });
  const [page, setPage] = useState(0);
  const { lines, more } = useMemo(
    () => logPage(log, search.needle, search.context, page),
    [log, search, page],
  );
  function apply(needle: string) {
    setError(false);
    setSearch({ needle, context, revision: search.revision + 1 });
    setPage(0);
  }
  return (
    <>
      <form
        className="row"
        autoComplete="off"
        onSubmit={(event) => {
          event.preventDefault();
          if (!draft || draft.length > 400 || Array.from(draft).length > 200) {
            setError(true);
            field.current?.focus();
            return;
          }
          apply(draft);
        }}
      >
        <label>
          Find text
          <textarea
            ref={field}
            rows={1}
            value={draft}
            spellCheck={false}
            autoCapitalize="off"
            aria-describedby="log-help"
            aria-invalid={error}
            onChange={(event) => {
              setDraft(event.target.value);
              setError(false);
            }}
            onKeyDown={(event) => {
              if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
                event.preventDefault();
                event.currentTarget.form?.requestSubmit();
              }
            }}
          />
        </label>
        <label>
          Context lines
          <select value={context} onChange={(event) => setContext(Number(event.target.value))}>
            {Array.from({ length: 11 }, (_, n) => (
              <option key={n}>{n}</option>
            ))}
          </select>
        </label>
        <button className="primary">Search</button>
        <button
          type="button"
          onClick={() => {
            setDraft("");
            apply("");
            field.current?.focus();
          }}
        >
          Clear
        </button>
      </form>
      <p id="log-help" className="hint">
        Case-sensitive literal, 1–200 characters. Shift+Enter adds a line break. Context stays
        within each chunk.
      </p>
      {error && <p role="alert">Enter 1–200 characters to search.</p>}
      <div className="row">
        <strong role="status">
          {!lines.length
            ? "No matches."
            : (search.needle ? "Search results" : "All output") + " · Page " + (page + 1)}
        </strong>
        {search.needle && (search.needle !== draft || search.context !== context) && (
          <span className="subtle">Search again to apply your changes.</span>
        )}
        {(page > 0 || more) && (
          <>
            <span className="subtle">Up to {pageSize} lines per page</span>
            <button disabled={!page} onClick={() => setPage(page - 1)}>
              Previous page
            </button>
            <button disabled={!more} onClick={() => setPage(page + 1)}>
              Next page
            </button>
          </>
        )}
      </div>
      {!!lines.length && (
        <ol key={search.revision} aria-label="Log lines">
          {lines.map((line) => (
            <Line key={line.number} line={line} />
          ))}
        </ol>
      )}
    </>
  );
}

function Line({ line }: { line: LogLine }) {
  // Page in both directions from the first hit, keeping the same segment boundaries.
  const [offset, setOffset] = useState(
    line.match === null || line.end - line.start <= partSize
      ? line.start
      : Math.max(line.start, line.match - 100),
  );
  const { start, end, text } = logPart(line, offset);
  const long = start > line.start || end < line.end;
  return (
    <li className={line.match !== null ? "matched" : undefined}>
      <span>L{line.number}</span>
      <span>
        {line.chunk.phase} {line.chunk.step_ordinal}
        {line.match !== null && <strong> · Match</strong>}
      </span>
      <div>
        <code>
          {start > line.start && "…"}
          {text}
          {end < line.end && "…"}
        </code>
        {long && (
          <div className="row" role="group" aria-label={"Line " + line.number}>
            <span>Showing part of this long line</span>
            <button disabled={start === line.start} onClick={() => setOffset(offset - partSize)}>
              Previous part
            </button>
            <button disabled={end === line.end} onClick={() => setOffset(offset + partSize)}>
              Next part
            </button>
          </div>
        )}
      </div>
    </li>
  );
}
