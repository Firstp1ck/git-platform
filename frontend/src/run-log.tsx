import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useLocation } from "react-router";
import { logLines, visible, type Log } from "./automation";

// A log of blank lines can fit more than a quarter million anchors.
const pageSize = 250;
export function RunLog({ data, pending }: { data: Log; pending: boolean }) {
  const { pathname, search, hash, key } = useLocation();
  const [find, setFind] = useState("");
  const [step, setStep] = useState("");
  const [context, setContext] = useState(2);
  const rows = useMemo(
    () => logLines(data.chunks, step, find, context),
    [data.chunks, step, find, context],
  );
  const matches = find ? rows.filter((r) => r.match).length : 0;
  const [offset, setOffset] = useState(0);
  const last = useRef("");
  const selected = hash.slice(1);
  const start = Math.min(offset, Math.floor(Math.max(0, rows.length - 1) / pageSize) * pageSize);
  const heading = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!selected) {
      last.current = "";
      return;
    }
    const anchor = key + ":" + selected;
    if (last.current === anchor || !selected.startsWith("step-")) return;
    const index = rows.findIndex((row) => "step-" + row.step + "-L" + row.line === selected);
    if (index < 0) {
      if (
        (find || step) &&
        logLines(data.chunks, "", "", 0).some(
          (row) => "step-" + row.step + "-L" + row.line === selected,
        )
      ) {
        setFind("");
        setStep("");
      }
      return;
    }
    if (index < start || index >= start + pageSize) {
      setOffset(Math.floor(index / pageSize) * pageSize);
      return;
    }
    last.current = anchor;
    const target = document.getElementById(selected);
    target?.focus({ preventScroll: true });
    target?.scrollIntoView({ block: "center" });
  }, [key, selected, rows, start, find, step, data.chunks]);
  if (data.expired) return <span role="status">Log expired. Output is retained for 30 days.</span>;
  if (pending)
    return <span role="status">Log pending until the run finishes and final checks pass.</span>;
  function page(next: number) {
    setOffset(next);
    heading.current?.focus();
  }
  return (
    <>
      {data.truncated && <strong role="alert">Output truncated at 256 KiB.</strong>}
      {!data.chunks.length ? (
        <span>No output was published for this attempt.</span>
      ) : (
        <>
          <div className="row lookup">
            <label>
              Search log
              <input
                type="search"
                value={find}
                maxLength={200}
                onChange={(e) => {
                  setFind(e.target.value);
                  setOffset(0);
                }}
              />
            </label>
            <label>
              Step
              <select
                value={step}
                onChange={(e) => {
                  setStep(e.target.value);
                  setOffset(0);
                }}
              >
                <option value="">All steps</option>
                {data.chunks.map((c) => (
                  <option key={c.step}>{c.step}</option>
                ))}
              </select>
            </label>
            <label>
              Context lines
              <select
                value={context}
                onChange={(e) => {
                  setContext(Number(e.target.value));
                  setOffset(0);
                }}
              >
                {Array.from({ length: 11 }, (_, i) => (
                  <option key={i}>{i}</option>
                ))}
              </select>
            </label>
            <button
              onClick={() => {
                setFind("");
                setStep("");
                setContext(2);
                setOffset(0);
              }}
            >
              Clear search
            </button>
          </div>
          <span className="hint">
            Literal, case-sensitive search. Line numbers restart at each step.
          </span>
          <div ref={heading} tabIndex={-1} role="status">
            {!rows.length
              ? find
                ? "No matches."
                : "No captured text."
              : find
                ? matches + (matches === 1 ? " matching line" : " matching lines")
                : null}
            {rows.length > pageSize && (
              <span>
                {" "}
                Showing {start + 1}–{Math.min(start + pageSize, rows.length)} of {rows.length}{" "}
                lines.
              </span>
            )}
          </div>
          <div className="run-output">
            {rows.slice(start, start + pageSize).map((row, i) => {
              const id = "step-" + row.step + "-L" + row.line;
              const previous = rows[start + i - 1];
              return (
                <div key={id}>
                  {(!i || previous?.step !== row.step || previous.line !== row.line - 1) && (
                    <strong>
                      {row.step} · line {row.line}
                    </strong>
                  )}
                  <div
                    className={
                      "log-row" + (row.match ? " hit" : "") + (id === selected ? " selected" : "")
                    }
                  >
                    <Link
                      id={id}
                      aria-label={row.step + " line " + row.line}
                      to={pathname + search + "#" + id}
                    >
                      {row.line}
                    </Link>
                    <code>{visible(row.text)}</code>
                  </div>
                </div>
              );
            })}
          </div>
          {rows.length > pageSize && (
            <nav className="row" aria-label="Log pages">
              {start > 0 && <button onClick={() => page(start - pageSize)}>Previous lines</button>}
              {start + pageSize < rows.length && (
                <button className="push" onClick={() => page(start + pageSize)}>
                  Next lines
                </button>
              )}
            </nav>
          )}
        </>
      )}
    </>
  );
}
