import { useEffect, useRef, useState } from "react";
import { Link } from "react-router";
import { X } from "lucide-react";
import { useRead } from "./api";
import { recent, searchHint, unsupported, validSearch } from "./library";
import { LastChange } from "./library-pages";
import { Loading, Problem } from "./ui";

export function Switcher({ current }: { current: number }) {
  const trigger = useRef<HTMLButtonElement>(null);
  const container = useRef<HTMLDivElement>(null);
  const [open, setOpen] = useState(false);
  function close() {
    setOpen(false);
    trigger.current?.focus();
  }
  useEffect(() => {
    if (!open) return;
    function outside(event: PointerEvent) {
      if (event.target instanceof Node && !container.current?.contains(event.target))
        setOpen(false);
    }
    document.addEventListener("pointerdown", outside);
    return () => document.removeEventListener("pointerdown", outside);
  }, [open]);
  return (
    <div
      className="repo-switch"
      ref={container}
      onBlur={(event) => {
        if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget))
          setOpen(false);
      }}
      onKeyDown={(event) => {
        if (open && event.key === "Escape" && !event.nativeEvent.isComposing) {
          event.preventDefault();
          close();
        }
      }}
    >
      <button ref={trigger} aria-expanded={open} onClick={() => setOpen(!open)}>
        Switch repository <span aria-hidden="true">⌄</span>
      </button>
      {open && <Recent current={current} close={close} />}
    </div>
  );
}

function Recent({ current, close }: { current: number; close: () => void }) {
  const search = useRef<HTMLInputElement>(null);
  const [q, setQ] = useState("");
  const valid = !q || validSearch(q);
  const { data, error, retry } = useRead(
    valid ? "/recent" + (q ? "?" + new URLSearchParams({ q }) : "") : null,
    recent,
  );
  return (
    <section className="panel recent" aria-label="Recent repositories">
      <div className="row">
        <label htmlFor="recent">Search repositories and stars</label>
        <button className="icon push" aria-label="Close switcher" onClick={close}>
          <X />
        </button>
      </div>
      <input
        ref={search}
        id="recent"
        type="search"
        autoFocus
        autoComplete="off"
        value={q}
        aria-invalid={!valid}
        onChange={(e) => setQ(e.target.value)}
      />
      {!valid ? (
        <p role="alert">{searchHint}</p>
      ) : error ? (
        <Problem
          error={error}
          retry={() => {
            search.current?.focus();
            retry();
          }}
        >
          {unsupported(error) && (
            <>
              Switching isn’t available on this host. <Link to="/">View repositories</Link>
            </>
          )}
        </Problem>
      ) : !data ? (
        <Loading>Finding repositories</Loading>
      ) : (
        <>
          <p className="subtle" role="status">
            {!data.items.length
              ? q
                ? "No matches. Try a shorter name."
                : "No memberships or stars yet."
              : data.more
                ? "Showing the latest 15 changes. Search to narrow the list."
                : "Most recently changed first"}
          </p>
          <div className="recent-results">
            {data.items.map(({ repo, change }) => (
              <Link
                className="entry"
                key={repo.id}
                to={"/repos/" + repo.id}
                aria-current={current === repo.id ? "true" : undefined}
              >
                <span>
                  {repo.owner} / <strong>{repo.name}</strong>
                  {current === repo.id && " · Current"}
                </span>
                <LastChange change={change} />
              </Link>
            ))}
          </div>
        </>
      )}
    </section>
  );
}
