import { useLayoutEffect, useRef, useState } from "react";
import { Link } from "react-router";
import { ArrowDown, ArrowUp } from "lucide-react";
import { ack, repo as repoSchema, type Failure, type Repo, useRead, useWrite } from "./api";
import { editor, pinLimit, searchHint, unsupported, useLibrary, validSearch } from "./library";
import { LeaveGuard, Loading, Problem, WriteProblem } from "./ui";

const path = "/account/pins";
const fullName = (item: Repo) => item.owner + "/" + item.name;
const ids = (items: Repo[]) => items.map((item) => item.id).join(",");
function denied(error?: Failure) {
  return error?.status === 401 || (error?.status === 403 && error.code !== "csrf_failed");
}
function Project({ item }: { item: Repo }) {
  return <Link to={"/repos/" + item.id}>{fullName(item)}</Link>;
}

export function PinEditor() {
  const [failure, setFailure] = useState<Failure>();
  return (
    <>
      <div className="heading">
        <h1>Public pins</h1>
        <Link to="/account">Account</Link>
      </div>
      {failure ? (
        <Problem error={failure} retry={() => setFailure(undefined)}>
          Check account access before editing pins.
        </Problem>
      ) : (
        <Edit onDenied={setFailure} />
      )}
    </>
  );
}

function Edit({ onDenied }: { onDenied: (error: Failure) => void }) {
  const { data, error, retry } = useRead(path, editor);
  useLayoutEffect(() => {
    if (error && denied(error)) onDenied(error);
  }, [error, onDenied]);
  const save = useWrite(path, ack, true);
  const [draft, setDraft] = useState<Repo[]>();
  const [confirmed, setConfirmed] = useState(false);
  const [comparison, setComparison] = useState<number[]>();
  const [saved, setSaved] = useState(false);
  const [message, setMessage] = useState("");
  const selected = draft ?? data?.items ?? [];
  const dirty = !!comparison || save.locked || (!!data && ids(selected) !== ids(data.items));
  const publish = !data?.items.length && !!selected.length;

  function edit(items: Repo[] | undefined, note: string) {
    setDraft(items);
    setSaved(false);
    setMessage(note);
    setConfirmed(false);
    save.clearError();
  }
  function submit() {
    if (!data) return;
    save.send(
      save.attempt?.payload ?? {
        version: String(data.version),
        ids: ids(selected),
        confirm: publish && confirmed ? "public" : "",
      },
      () => {
        edit(undefined, "");
        setSaved(true);
        retry();
      },
      (problem) => {
        if (denied(problem) || unsupported(problem)) return onDenied(problem);
        if (
          problem.status === 409 &&
          (problem.code === "pins_changed" || problem.code === "pin_unavailable")
        ) {
          // Only keep identifiers across an eligibility change. Names and links
          // must come from a new authorized response.
          setComparison(selected.map((item) => item.id));
          setDraft(undefined);
          setConfirmed(false);
          retry();
        }
      },
    );
  }

  return (
    <>
      <LeaveGuard
        active={dirty}
        message="Leaving clears your pin edits. A submitted order may still be saved."
      />
      {saved && (
        <p role="status" className="notice">
          Save confirmed.{" "}
          {data
            ? "Showing the current order."
            : error
              ? "Couldn’t refresh the current order."
              : "Checking the current order."}
        </p>
      )}
      {error ? (
        <Problem error={error} retry={retry}>
          {unsupported(error)
            ? "This host doesn’t support public pins."
            : "Could not load the saved order."}
        </Problem>
      ) : !data ? (
        <Loading>Loading saved pins</Loading>
      ) : comparison ? (
        <section className="panel pad stack">
          <WriteProblem {...save} />
          <div className="pair">
            <div>
              <h2>Your proposed order</h2>
              {comparison.length ? (
                <ol>
                  {comparison.map((id) => (
                    <li key={id}>
                      <Compared id={id} saved={data.items} />
                    </li>
                  ))}
                </ol>
              ) : (
                <p>No pins</p>
              )}
            </div>
            <div>
              <h2>Current saved order</h2>
              {data.items.length ? (
                <ol>
                  {data.items.map((item) => (
                    <li key={item.id}>
                      <Project item={item} />
                    </li>
                  ))}
                </ol>
              ) : (
                <p>No pins</p>
              )}
            </div>
          </div>
          <button
            className="primary"
            onClick={() => {
              setComparison(undefined);
              save.clearError();
              setMessage("Loaded the saved order. Make your changes again.");
            }}
          >
            Start again from saved order
          </button>
        </section>
      ) : (
        <div className="pin-layout">
          <section className="panel pin-order">
            <h2 id="pin-order" tabIndex={-1}>
              Profile order
            </h2>
            <p role="status">
              {selected.length} of {pinLimit} pinned · {pinLimit - selected.length} remaining
              <span className="sr"> {message}</span>
            </p>
            <Order items={selected} locked={save.locked} edit={edit} />
            <p className="notice" id="publication">
              Public pins can make your profile, the list and your current and future biography
              visible to anyone.
            </p>
            {publish && (
              <label className="consent">
                <input
                  type="checkbox"
                  aria-describedby="publication"
                  checked={confirmed}
                  disabled={save.locked}
                  onChange={(e) => setConfirmed(e.target.checked)}
                />
                I agree to make these public
              </label>
            )}
            <WriteProblem {...save} />
            <div className="row">
              <button
                className="primary"
                disabled={!dirty || save.pending || (publish && !confirmed)}
                onClick={submit}
              >
                {save.pending ? "Saving…" : save.attempt ? "Retry save" : "Save pins"}
              </button>
              <button
                disabled={!dirty || save.locked}
                onClick={() => edit(data.items, "Changes discarded.")}
              >
                Discard changes
              </button>
            </div>
          </section>
          <Picker
            selected={selected}
            locked={save.locked}
            add={(item) => edit([...selected, item], "Added " + fullName(item))}
            onDenied={onDenied}
          />
        </div>
      )}
    </>
  );
}

function Compared({ id, saved }: { id: number; saved: Repo[] }) {
  const item = saved.find((repo) => repo.id === id);
  const { data, error, retry } = useRead(item ? null : "/repos/" + id, repoSchema);
  if (item) return <Project item={item} />;
  if (error)
    return denied(error) || error.status === 404 ? (
      "Unavailable"
    ) : (
      <Problem error={error} retry={retry} />
    );
  if (!data) return "Checking access…";
  return data.visibility === "public" ? <Project item={data} /> : "Unavailable";
}

type EditOrder = (items: Repo[], message: string) => void;
function Order({ items, locked, edit }: { items: Repo[]; locked: boolean; edit: EditOrder }) {
  const list = useRef<HTMLOListElement>(null);
  const focus = useRef<{ position: number; action: number } | null>(null);
  useLayoutEffect(() => {
    if (focus.current === null) return;
    const target = list.current?.children[focus.current.position];
    const same = target?.querySelectorAll("button")[focus.current.action];
    (same && !same.disabled
      ? same
      : (target?.querySelector<HTMLButtonElement>("button:enabled") ?? list.current)
    )?.focus();
    focus.current = null;
  }, [items]);
  function move(index: number, offset: number) {
    const next = [...items];
    const [item] = next.splice(index, 1);
    const position = index + offset;
    if (offset) next.splice(position, 0, item!);
    focus.current = {
      position: Math.min(position, next.length - 1),
      action: offset < 0 ? 0 : offset > 0 ? 1 : 2,
    };
    edit(
      next,
      offset
        ? "Moved " + fullName(item!) + " to position " + (position + 1)
        : "Removed " + fullName(item!),
    );
  }
  return (
    <ol ref={list} tabIndex={-1} aria-label="Pin order">
      {items.map((item, index) => (
        <li key={item.id}>
          <div className="row">
            <Project item={item} />
            <div className="row push">
              <button
                className="icon"
                aria-label={"Move " + fullName(item) + " up"}
                disabled={locked || !index}
                onClick={() => move(index, -1)}
              >
                <ArrowUp />
              </button>
              <button
                className="icon"
                aria-label={"Move " + fullName(item) + " down"}
                disabled={locked || index === items.length - 1}
                onClick={() => move(index, 1)}
              >
                <ArrowDown />
              </button>
              <button
                aria-label={"Remove " + fullName(item)}
                disabled={locked}
                onClick={() => move(index, 0)}
              >
                Remove
              </button>
            </div>
          </div>
        </li>
      ))}
    </ol>
  );
}

function Picker({
  selected,
  locked,
  add,
  onDenied,
}: {
  selected: Repo[];
  locked: boolean;
  add: (item: Repo) => void;
  onDenied: (error: Failure) => void;
}) {
  const [stars, setStars] = useState(false);
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(1);
  const params = new URLSearchParams({ ownership: stars ? "others" : "mine" });
  if (query) params.set("q", query);
  if (page > 1) params.set("page", String(page));
  const valid = !query || validSearch(query);
  const { data, error, retry } = useLibrary(stars, valid ? params : null);
  useLayoutEffect(() => {
    if (error && denied(error)) onDenied(error);
  }, [error, onDenied]);
  return (
    <section className="panel pin-picker">
      <h2>Choose repositories</h2>
      <p>
        Pin public repositories you own or have starred, including forks. Other owners’ projects
        need a star even if you collaborate.
      </p>
      <div className="row">
        {["Yours", "Starred"].map((label, i) => (
          <button
            key={label}
            aria-pressed={stars === !!i}
            onClick={() => {
              setStars(!!i);
              setPage(1);
            }}
          >
            {label}
          </button>
        ))}
      </div>
      {selected.length > 0 && (
        <a className="review-pins" href="#pin-order">
          {selected.length === pinLimit
            ? "All slots full. Remove a pin to add another."
            : "Review pins (" + selected.length + ")"}
        </a>
      )}
      <label>
        Search repositories
        <input
          type="search"
          value={query}
          autoComplete="off"
          aria-invalid={!valid}
          onChange={(event) => {
            setQuery(event.target.value);
            setPage(1);
          }}
        />
      </label>
      {!valid ? (
        <p role="alert">{searchHint}</p>
      ) : error ? (
        <Problem error={error} retry={retry}>
          {unsupported(error) && "This host doesn’t support the pin picker."}
        </Problem>
      ) : !data ? (
        <Loading>Loading choices</Loading>
      ) : (
        <>
          <p role="status" className="subtle">
            {data.total
              ? data.total +
                (data.total === 1 ? " repository" : " repositories") +
                " · Page " +
                page
              : query
                ? "No matches. Try another name."
                : stars
                  ? "No stars from other owners yet."
                  : "You don’t own any repositories yet."}
          </p>
          {data.items.map(({ repo, starred, fork }) => {
            const added = selected.some((item) => item.id === repo.id);
            const privateRepo = repo.visibility === "private";
            const eligible = !privateRepo && (!stars || starred);
            return (
              <div className="row choice" key={repo.id}>
                <div>
                  <Project item={repo} />
                  {fork && " · Fork"}
                  {privateRepo && (
                    <p className="subtle">Private repositories can’t appear on a public profile.</p>
                  )}
                </div>
                <button
                  disabled={locked || added || !eligible || selected.length === pinLimit}
                  aria-label={(added ? "Pinned " : "Add ") + fullName(repo)}
                  onClick={() => add(repo)}
                >
                  {added ? "Pinned" : "Add"}
                </button>
              </div>
            );
          })}
          <div className="row">
            {page > 1 && <button onClick={() => setPage(page - 1)}>Previous</button>}
            {data.next && (
              <button className="push" onClick={() => setPage(page + 1)}>
                Next
              </button>
            )}
          </div>
        </>
      )}
    </section>
  );
}
