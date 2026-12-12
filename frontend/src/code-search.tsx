import { useEffect, useRef, useState } from "react";
import { Link, useLocation, useNavigate, useSearchParams } from "react-router";
import { Search } from "lucide-react";
import { useRead } from "./api";
import {
  type Query,
  queryError,
  readQuery,
  resultLink,
  searchLink,
  searchParams,
  searchPath,
} from "./code-query";
import { matches, symbols, type Scan } from "./discovery";
import { CopyValue, Loading, Pages, Problem } from "./ui";

type Visit = { pathname: string; search: string };
export function CodeSearch({ previous }: { previous?: Visit }) {
  const { key } = useLocation();
  const [params] = useSearchParams();
  return (
    <SearchForm
      key={key}
      initial={readQuery(params)}
      submitted={params.has("q")}
      previous={previous}
    />
  );
}

function SearchForm({
  initial,
  submitted,
  previous,
}: {
  initial: Query;
  submitted: boolean;
  previous?: Visit;
}) {
  const navigate = useNavigate();
  const location = useLocation();
  // Back can restore the same history key before a new search has rendered.
  // Tie unsubmitted edits to the visit, so the URL wins on a return.
  const [draft, setDraft] = useState<{ visit: typeof location; query: Query; error: string }>();
  const editing = draft?.visit === location ? draft : undefined;
  const query = editing?.query ?? initial;
  const error = editing?.error ?? (submitted ? queryError(initial) : "");
  const active = submitted && !error && !editing;
  const {
    data,
    error: failure,
    retry,
  } = useRead(
    active ? searchPath + "?" + searchParams(initial, "api") : null,
    initial.mode === "symbol" ? symbols : matches,
  );
  const [from] = useState(() => {
    if (!previous) return;
    const hit = new URLSearchParams(previous.search);
    if (hit.get("origin") === "code" && searchLink(readQuery(hit, true)) === searchLink(initial))
      return { root: previous.pathname, hit };
  });
  function edit(fields: Partial<Query>) {
    setDraft({ visit: location, query: { ...query, ...fields, before: "" }, error: "" });
  }
  const symbol = query.mode === "symbol";
  const busy = active && !data && !failure;
  return (
    <div className="stack">
      <div className="heading">
        <h1>Search code</h1>
        <Link to="/explore">Explore repositories</Link>
      </div>
      <form
        autoComplete="off"
        className="panel pad global-search"
        role="search"
        onSubmit={(e) => {
          e.preventDefault();
          const next = { ...query, before: "" };
          const problem = queryError(next);
          if (problem) return setDraft({ visit: location, query, error: problem });
          navigate(searchLink(next));
        }}
      >
        <label>
          Query
          <input
            type="search"
            autoCapitalize="none"
            autoComplete="off"
            spellCheck={false}
            value={query.q}
            onChange={(e) => edit({ q: e.target.value })}
            aria-describedby="mode-hint"
          />
        </label>
        <label>
          Mode
          <select
            value={query.mode}
            onChange={(e) => edit({ mode: e.target.value, definitions: false })}
          >
            <option value="literal">Literal</option>
            <option value="regex">Regex</option>
            <option value="symbol">Symbol</option>
          </select>
        </label>
        <label>
          Repository ID
          <input
            inputMode="numeric"
            placeholder="All readable"
            value={query.repo}
            onChange={(e) => edit({ repo: e.target.value, ...(!e.target.value && { ref: "" }) })}
          />
        </label>
        <label>
          Branch
          <input
            spellCheck={false}
            autoCapitalize="none"
            placeholder="Default"
            disabled={!query.repo}
            value={query.ref}
            onChange={(e) => edit({ ref: e.target.value })}
          />
        </label>
        <button className="primary" disabled={busy}>
          <Search />
          Search
        </button>
        <span className="subtle" id="mode-hint">
          {symbol
            ? "Whole-word text matches. Likely definitions include Python and JavaScript or TypeScript declarations. References may belong to unrelated symbols."
            : query.mode === "regex"
              ? "Git extended regular expressions. Backreferences and counted repetitions are unsupported."
              : "Exact text, case sensitive."}
        </span>
        {symbol && (
          <label className="row check">
            <input
              type="checkbox"
              checked={query.definitions}
              onChange={(e) => edit({ definitions: e.target.checked })}
            />
            Likely definitions only
          </label>
        )}
        {error && <span role="alert">{error}</span>}
        <Link to={searchPath}>Clear filters</Link>
      </form>
      {failure ? (
        <Problem
          error={failure}
          retry={
            failure.code === "limit_exceeded" || failure.code === "invalid_input"
              ? undefined
              : retry
          }
        >
          {failure.code === "limit_exceeded"
            ? "Narrow the query or choose one repository."
            : failure.code === "invalid_input" && "Check the query and branch."}
        </Problem>
      ) : busy ? (
        <Loading>Searching code</Loading>
      ) : (
        data && (
          <>
            <div className="row">
              <strong role="status">
                {data.items.length} {data.items.length === 1 ? "repository" : "repositories"} on
                this page
              </strong>
              {!initial.repo && (
                <span className="subtle">
                  Up to five repositories per page, newest IDs first. Originals appear before forks
                  within each page.
                </span>
              )}
            </div>
            {!data.items.length && <p className="notice">No readable repositories on this page.</p>}
            {data.items.map((row) => (
              <Results
                key={row.repo.id}
                row={row}
                query={initial}
                previous={from?.root === "/repos/" + row.repo.id ? from.hit : undefined}
              />
            ))}
            <Pages
              path={searchLink({ ...initial, before: "" })}
              before={initial.before}
              next={data.next}
              label="Code search pages"
            />
          </>
        )
      )}
    </div>
  );
}

const statuses = {
  empty: "Empty repository",
  unsupported: "Unsupported paths or matching lines",
  too_large: "Too large to show. Narrow the query.",
  unavailable: "Scan unavailable. Search again later.",
};
function Results({
  row,
  query,
  previous,
}: {
  row: Scan;
  query: Query;
  previous?: URLSearchParams;
}) {
  const { repo, ref, oid, status, items } = row;
  const visible = query.definitions
    ? items.filter((hit) => "definition" in hit && hit.definition)
    : items;
  const moved = previous && oid && previous.get("oid") !== oid;
  const selected = useRef<HTMLAnchorElement>(null);
  useEffect(() => {
    selected.current?.focus();
  }, []);
  return (
    <details className="panel scan" open={visible.length > 0 || !!moved}>
      <summary>
        <strong>
          {repo.owner}/{repo.name}
        </strong>
        {ref && (
          <code>
            {ref} · {oid.slice(0, 8)}
          </code>
        )}
        <span>
          {status !== "ok"
            ? statuses[status]
            : !items.length
              ? "No matches"
              : !visible.length
                ? "No likely definitions"
                : query.definitions
                  ? visible.length +
                    " likely " +
                    (visible.length === 1 ? "definition" : "definitions") +
                    " of " +
                    items.length +
                    " matches"
                  : items.length + (items.length === 1 ? " match" : " matches")}
        </span>
      </summary>
      <div className="row tip">
        <Link to={"/repos/" + repo.id}>Repository #{repo.id}</Link>
        {oid && (
          <CopyValue value={oid} short label={"commit ID for " + repo.owner + "/" + repo.name} />
        )}
        {!query.repo && (
          <Link
            className="push"
            to={searchLink({ ...query, repo: String(repo.id), ref: "", before: "" })}
          >
            Search only here
          </Link>
        )}
      </div>
      {moved && (
        <p className="notice" role="status">
          The branch moved. These matches reflect the current revision.
        </p>
      )}
      {oid &&
        visible.map((hit) => {
          const returning =
            previous &&
            !moved &&
            previous.get("path") === hit.path &&
            previous.get("line") === String(hit.line) &&
            previous.get("ref") === ref;
          return (
            <Link
              className="entry result reveal"
              key={hit.path + ":" + hit.line}
              ref={returning ? selected : undefined}
              to={resultLink(query, repo.id, ref, oid, hit.path, hit.line)}
            >
              <span className="row">
                <strong>
                  <bdi>{hit.path}</bdi> · Line {hit.line}
                </strong>
                {query.mode === "symbol" && (
                  <span>
                    {"definition" in hit && hit.definition ? "Likely definition" : "Reference"}
                  </span>
                )}
              </span>
              {hit.text === "" ? (
                <span className="subtle">Empty line</span>
              ) : (
                <code>{hit.text}</code>
              )}
            </Link>
          );
        })}
    </details>
  );
}
