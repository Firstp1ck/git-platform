import { useContext, useRef, useState, type ReactNode } from "react";
import { ArrowRight, ChevronRight } from "lucide-react";
import { Access, useRead } from "./api";
import { visible } from "./automation";
import { matchGraph, runGraph, type GraphNode } from "./action-graph";
import { tone, words, type Run } from "./action-runs";
import { Loading, Problem } from "./ui";
import "./actions-graph.css";

export function DependencyGraph({ api, item }: { api: string; item?: Run }) {
  const [open, setOpen] = useState(false);
  const { generation, checking } = useContext(Access);
  const latest = item?.latest_attempt;
  const result = useRead(
    open && latest && !checking ? api + "/graph" : null,
    runGraph,
    false,
    latest ? String(latest.id) : null,
    { version: generation },
  );
  if (!item || checking || !latest) return null;
  const nodes = result.data && matchGraph(item, result.data);
  return (
    <section className="panel action-preview action-graph" aria-label="Dependency graph">
      <button
        className="disclosure"
        aria-expanded={open}
        aria-controls="run-graph"
        onClick={() => setOpen(!open)}
      >
        <ChevronRight aria-hidden="true" />
        Dependency graph
      </button>
      {open && (
        <div className="stack pad" id="run-graph">
          {result.error ? (
            <Problem
              error={{
                ...result.error,
                message:
                  result.error.status === 404
                    ? "The dependency graph is unavailable. Check the run or server support."
                    : result.error.code === "bad_response"
                      ? "The server returned an invalid dependency graph."
                      : "Could not load the dependency graph.",
              }}
              retry={result.retry}
            />
          ) : !result.data ? (
            <Loading>Loading dependency graph</Loading>
          ) : nodes === null ? (
            <p role="status">
              No dependency graph was recorded for attempt {latest.attempt_number}.
            </p>
          ) : !nodes ? (
            <p role="alert">
              The dependency graph is inconsistent or does not match this run and attempt. Refresh
              the run to check again.
            </p>
          ) : (
            <Explorer nodes={nodes} attempt={latest.attempt_number} />
          )}
        </div>
      )}
    </section>
  );
}

function Explorer({ nodes, attempt }: { nodes: Map<string, GraphNode>; attempt: number }) {
  const [selected, select] = useState(nodes.keys().next().value!);
  const [list, setList] = useState(false);
  const picker = useRef<HTMLSelectElement>(null);
  const node = nodes.get(selected)!;
  function follow(name: string) {
    select(name);
    picker.current?.focus();
  }
  function neighbors(label: string, names: string[]) {
    return names.length ? (
      <Group
        label={label}
        items={names}
        render={(name) => (
          <button onClick={() => follow(name)}>
            <code>{name}</code>
          </button>
        )}
      />
    ) : (
      <span className="subtle">No {label.toLowerCase()}</span>
    );
  }
  return (
    <>
      <div className="row graph-tools">
        <label>
          Job or call
          <select ref={picker} value={selected} onChange={(event) => select(event.target.value)}>
            {Array.from(nodes.keys(), (name) => (
              <option key={name}>{name}</option>
            ))}
          </select>
        </label>
        <div className="row" role="group" aria-label="Dependency view">
          <button aria-pressed={!list} onClick={() => setList(false)}>
            Graph
          </button>
          <button aria-pressed={list} onClick={() => setList(true)}>
            List
          </button>
        </div>
      </div>
      <div className="stack graph-detail" key={selected}>
        <div className={list ? "stack graph-list" : "graph-flow"}>
          {!list && (
            <>
              {neighbors("Prerequisites", node.needs)}
              <ArrowRight aria-hidden="true" className={node.needs.length ? "" : "absent"} />
            </>
          )}
          <div className="graph-current stack tight" aria-live="polite">
            <span>
              {node.kind === "call" ? "Reusable call" : "Job"} · attempt {attempt}
            </span>
            <h3>
              <code>{selected}</code>
            </h3>
            {node.kind === "job" && !node.rows.length && <span>No job rows yet</span>}
          </div>
          {list ? (
            neighbors("Prerequisites", node.needs)
          ) : (
            <ArrowRight aria-hidden="true" className={node.dependents.length ? "" : "absent"} />
          )}
          {neighbors("Dependents", node.dependents)}
        </div>
        {node.parent && (
          <div className="row">
            Inside call{" "}
            <button onClick={() => follow(node.parent!)}>
              <code>{node.parent}</code>
            </button>
          </div>
        )}
        {node.kind === "call" && neighbors("Call members", node.members)}
        {!!node.rows.length && (
          <Group
            label="Job rows"
            items={node.rows}
            render={(row) => (
              <>
                <strong className={"outcome " + tone(row.status)}>{words(row.status)}</strong> Job
                ID {row.id}
                {row.matrix_key && (
                  <>
                    {" "}
                    · Matrix <code>{visible(row.matrix_key)}</code>
                  </>
                )}
                {row.reused_from !== null && <> · Reused from job ID {row.reused_from}</>}
              </>
            )}
          />
        )}
      </div>
      {list && (
        <Group
          label="Jobs and calls"
          items={Array.from(nodes.values())}
          render={(entry) => (
            <div className="row">
              <button
                aria-current={entry.key === selected ? "true" : undefined}
                onClick={() => follow(entry.key)}
              >
                <span className="sr">Inspect </span>
                <code>{entry.key}</code>
              </button>
              <span className="subtle">
                {entry.kind === "call"
                  ? "Reusable call"
                  : !entry.rows.length
                    ? "No job rows yet"
                    : entry.rows.length === 1
                      ? words(entry.rows[0]!.status)
                      : entry.rows.length + " job rows"}
                {" · "}
                {entry.needs.length} {entry.needs.length === 1 ? "prerequisite" : "prerequisites"}
              </span>
            </div>
          )}
        />
      )}
    </>
  );
}

const pageSize = 6;

function Group<T>({
  label,
  items,
  render,
}: {
  label: string;
  items: T[];
  render: (item: T) => ReactNode;
}) {
  const [start, setStart] = useState(0);
  const end = Math.min(items.length, start + pageSize);
  return (
    <div className="stack graph-group">
      <strong aria-live="polite">
        {label} · {items.length > pageSize && `${start + 1}–${end} of `}
        {items.length}
      </strong>
      {items.length > pageSize && (
        <div className="row">
          <button
            aria-label={"Previous " + label.toLowerCase()}
            disabled={!start}
            onClick={() => setStart(start - pageSize)}
          >
            Previous
          </button>
          <button
            aria-label={"Next " + label.toLowerCase()}
            disabled={end === items.length}
            onClick={() => setStart(start + pageSize)}
          >
            Next
          </button>
        </div>
      )}
      <ul aria-label={label} role="list">
        {items.slice(start, end).map((item, index) => (
          <li key={start + index}>{render(item)}</li>
        ))}
      </ul>
    </div>
  );
}
