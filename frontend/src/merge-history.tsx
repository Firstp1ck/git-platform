import { useRef, useState, type ReactNode } from "react";
import { Link } from "react-router";
import type { z } from "zod";
import { positiveId, useRead } from "./api";
import { attempt, attempts, checks, decisions, type Attempt, type ReviewSummary } from "./landing";
import { CopyValue, Loading, Person, Problem, Timestamp } from "./ui";

export function Inputs({
  pair,
  source,
  target,
}: {
  pair: { head_oid: string; base_oid: string };
  source?: string;
  target?: string;
}) {
  return (
    <div className="merge-inputs">
      <div>
        <strong>Source {source && <bdi>{source}</bdi>}</strong>{" "}
        <CopyValue label="reviewed source commit" value={pair.head_oid} />
      </div>
      <div>
        <strong>Target {target && <bdi>{target}</bdi>}</strong>{" "}
        <CopyValue label="reviewed target commit" value={pair.base_oid} />
      </div>
    </div>
  );
}

export function Evidence({ item, root }: { item: Attempt; root: string }) {
  const { status, result } = item;
  return (
    <article className="stack evidence">
      <div className="row">
        <strong>
          Attempt #{item.id} · {status.replaceAll("_", " ")}
        </strong>
        <Link to={root + "/pulls/" + item.number + "?tab=merge"}>PR #{item.number}</Link>
        <Person user={item.actor} /> <Timestamp date={item.created_at} />
      </div>
      <span>
        {item.queued ? "Queued" : "Immediate"} {item.method} · Generation {item.generation}
      </span>
      {item.reason && <p>{item.reason}</p>}
      {status === "waiting" && (
        <p>
          {item.queued
            ? "Waiting for an operator to run the queue. Keep the original session active."
            : "Waiting for publication. If interrupted, ask an operator to reconcile this attempt before submitting again."}
        </p>
      )}
      {status === "publishing" && (
        <p>Publication is in progress. Refresh this attempt to check the result.</p>
      )}
      {status === "recovery_required" && (
        <p className="problem" role="alert">
          Contact the operator with attempt #{item.id}. Do not submit another merge.
        </p>
      )}
      {status === "failed" && <p>Review the comparison and submit a new attempt.</p>}
      <Inputs pair={item} />
      {status === "merged" &&
        (result ? (
          <>
            <strong className={result.verified ? "new" : "old"}>
              {result.verified ? "Merge verified" : "Merge evidence missing or unreadable"}
            </strong>
            <span>
              {result.reachable === null || !result.verified
                ? "Current reachability unknown."
                : result.reachable
                  ? "Reachable from the current target. Later commits may have changed the content."
                  : "No longer reachable from the current target."}
            </span>
            <div>
              Result commit <CopyValue label="result commit" value={result.oid} />
            </div>
            <div>
              Result tree <CopyValue label="result tree" value={result.tree} />
            </div>
            {result.parents.map((oid, index) => (
              <div key={index}>
                Parent {index + 1} <CopyValue label={"parent " + (index + 1)} value={oid} />
              </div>
            ))}
            {item.method === "squash" && (
              <span className="subtle">
                The reviewed source contributed its changes and is not a parent of the squash
                commit.
              </span>
            )}
          </>
        ) : (
          <p className="problem">
            Merge recorded. Evidence unavailable. Current reachability unknown.
          </p>
        ))}
    </article>
  );
}

function History<T extends { id: number }>({
  path,
  label,
  schema,
  render,
  version,
}: {
  path: string;
  label: string;
  schema: z.ZodType<{ items: T[]; next: number | null }>;
  render: (item: T) => ReactNode;
  version: number;
}) {
  const [before, setBefore] = useState<number | null>();
  const open = before !== undefined;
  const page = useRead(
    open ? path + (before ? "?before=" + before : "") : null,
    schema,
    false,
    null,
    { version },
  );
  return (
    <div className="stack">
      <div className="row">
        <button aria-expanded={open} onClick={() => setBefore(open ? undefined : null)}>
          {open ? "Hide" : "Show"} {label}
        </button>
        {before && <button onClick={() => setBefore(null)}>Newest</button>}
        {page.data?.next && (
          <button onClick={() => setBefore(page.data!.next)}>Older {label}</button>
        )}
      </div>
      {open &&
        (page.error ? (
          <Problem error={page.error} retry={page.retry} />
        ) : !page.data ? (
          <Loading>Loading {label}</Loading>
        ) : page.data.items.length ? (
          page.data.items.map((item) => (
            <article key={item.id} className="merge-row">
              {render(item)}
            </article>
          ))
        ) : (
          <p>No records on this page.</p>
        ))}
    </div>
  );
}

export function ReviewHistory({
  summary,
  root,
  version,
}: {
  summary: ReviewSummary;
  root: string;
  version: number;
}) {
  function context(item: {
    generation: number;
    head_oid: string;
    base_oid: string;
    actor: string;
    created_at: string;
  }) {
    const historical =
      item.generation !== summary.generation ||
      item.base_oid !== summary.revision?.base_oid ||
      item.head_oid !== summary.revision?.head_oid;
    return (
      <>
        <div className="row">
          <Person user={item.actor} /> <Timestamp date={item.created_at} />{" "}
          {historical && <strong>Historical</strong>} Generation {item.generation}
        </div>
        <div className="row subtle">
          From <CopyValue short label="historical source" value={item.head_oid} /> into{" "}
          <CopyValue short label="historical target" value={item.base_oid} />
        </div>
      </>
    );
  }
  return (
    <section className="panel pad stack">
      <h2>Review history</h2>
      <History
        path={root + "/reviews"}
        label="decision history"
        version={version}
        schema={decisions}
        render={(item) => (
          <>
            <strong>{item.decision.replaceAll("_", " ")}</strong>
            {context(item)}
            {item.body && <p className="review-body">{item.body}</p>}
          </>
        )}
      />
      <History
        path={root + "/checks"}
        label="check history"
        version={version}
        schema={checks}
        render={(item) => (
          <>
            <strong>
              Manual · {item.name} · {item.status}
            </strong>
            {context(item)}
          </>
        )}
      />
    </section>
  );
}

export function AttemptBrowser({ root, version }: { root: string; version: number }) {
  const [input, setInput] = useState("");
  const [selected, setSelected] = useState("");
  const read = useRead(selected ? root + "/merges/" + selected : null, attempt, true, null, {
    version,
  });
  const lookupResult = useRef<HTMLDivElement>(null);
  function lookup(id: string) {
    requestAnimationFrame(() => lookupResult.current?.focus());
    setInput(id);
    if (selected === id) read.retry();
    else setSelected(id);
  }
  return (
    <section className="panel pad stack">
      <h2>Repository attempts</h2>
      <form
        className="row grant"
        onSubmit={(event) => {
          event.preventDefault();
          if (positiveId.test(input)) lookup(input);
        }}
      >
        <label>
          Attempt ID
          <input
            required
            inputMode="numeric"
            pattern="[1-9][0-9]{0,17}"
            value={input}
            onChange={(event) => setInput(event.target.value)}
          />
        </label>
        <button>Look up attempt</button>
      </form>
      {selected && (
        <>
          <div className="row" ref={lookupResult} tabIndex={-1}>
            <strong>Lookup #{selected}</strong>{" "}
            <button onClick={read.retry} disabled={read.refreshing}>
              Refresh lookup
            </button>
          </div>
          {read.error && (
            <Problem error={read.error}>
              Could not verify attempt #{selected}.{" "}
              {read.data && "Showing the last known evidence."}
            </Problem>
          )}
          {(read.refreshing || (!read.error && !read.data)) && <Loading>Checking attempt</Loading>}
          {read.data &&
            (String(read.data.id) === selected ? (
              <Evidence item={read.data} root={root} />
            ) : (
              <p role="alert">The attempt ID did not match.</p>
            ))}
        </>
      )}
      <History
        path={root + "/merges"}
        label="repository attempts"
        version={version}
        schema={attempts}
        render={(item) => (
          <>
            <div className="row">
              <button onClick={() => lookup(String(item.id))}>Inspect #{item.id}</button>
              <Link to={root + "/pulls/" + item.number + "?tab=merge"}>PR #{item.number}</Link>
              {item.method} · {item.status.replaceAll("_", " ")}{" "}
              {item.status === "merged" && "(recorded only)"}
            </div>
            <div className="row subtle">
              <Person user={item.actor} /> <Timestamp date={item.created_at} />
            </div>
          </>
        )}
      />
    </section>
  );
}
