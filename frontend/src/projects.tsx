import { useContext, useEffect, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router";
import { Access, ack, positiveId, useRead, useWrite, validLength } from "./api";
import { type Card, columns, created, project, projects, targets } from "./discovery";
import { LeaveGuard, Loading, Missing, Problem, WriteProblem } from "./ui";

type Props = { root: string; writer: boolean };
export function Projects({ root, writer }: Props) {
  const path = root + "/projects";
  const { data, error, retry } = useRead(path, projects);
  const { checking } = useContext(Access);
  return (
    <>
      <div className="heading">
        <h1>Projects</h1>
        <button onClick={retry}>Refresh projects</button>
      </div>
      {writer && (
        <div hidden={checking}>
          <NewProject path={path} />
        </div>
      )}
      <section className="panel">
        {error ? (
          <Problem error={error} retry={retry} />
        ) : !data ? (
          <Loading>Loading projects</Loading>
        ) : !data.items.length ? (
          <p className="notice">No projects yet.</p>
        ) : (
          data.items.map((item) => (
            <Link className="entry row" key={item.id} to={path + "/" + item.id}>
              <strong>{item.name}</strong>
            </Link>
          ))
        )}
      </section>
    </>
  );
}

function NewProject({ path }: { path: string }) {
  const [name, setName] = useState("");
  const create = useWrite(path, created, true);
  const navigate = useNavigate();
  const valid = !!name.trim() && validLength(name, 80);
  return (
    <form
      className="row panel toolbar filters"
      onSubmit={(e) => {
        e.preventDefault();
        if (valid)
          create.send(create.attempt?.payload ?? { name }, (result) =>
            navigate(path + "/" + result.id),
          );
      }}
    >
      <label>
        Project name
        <input
          required
          value={name}
          readOnly={create.locked}
          onChange={(e) => {
            setName(e.target.value);
            create.clearError();
          }}
        />
      </label>
      <button className="primary" disabled={!valid || create.pending}>
        {create.pending ? "Creating…" : create.attempt ? "Retry project" : "Create project"}
      </button>
      {name && !valid && <span role="alert">Enter a nonblank name of up to 80 characters.</span>}
      <WriteProblem {...create} />
    </form>
  );
}

const labels = { triage: "Triage", planned: "Planned", active: "Active", done: "Done" };
const kinds = { issue: "Issue", pull: "Pull request" };
function keyFor(item: Pick<Card, "kind" | "number">) {
  return item.kind + "-" + item.number;
}
export function Board(props: Props) {
  const { project = "" } = useParams();
  if (!positiveId.test(project)) return <Missing />;
  return <Project key={project} {...props} path={props.root + "/projects/" + project} />;
}

type Move = (fields: Record<string, string>) => void;
function Project({ root, writer, path }: Props & { path: string }) {
  const { checking } = useContext(Access);
  const board = useRead(path, project, true, null, { withLifecycle: true });
  const { error, retry, refreshing } = board;
  const data = error && !error.uncertain ? undefined : board.data;
  const save = useWrite(path + "/items", ack, true, writer);
  const [saved, setSaved] = useState(false);
  // A card can change columns while an unsubmitted destination is still being edited.
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  useEffect(() => {
    if (!writer || !data) {
      setDrafts({});
      return;
    }
    setDrafts((previous) => {
      const retained: Record<string, string> = {};
      for (const item of data.items) {
        const id = keyFor(item);
        const choice = previous[id];
        if (choice && choice !== item.column) retained[id] = choice;
      }
      return retained;
    });
  }, [writer, data]);
  const focus = useRef<string[]>([]);
  const feedback = useRef<HTMLDivElement>(null);
  const locked = save.locked || !!error || refreshing || !!checking;
  useEffect(() => {
    if (checking || refreshing) return;
    if (save.error || error) feedback.current?.focus();
    else if (data && focus.current.length) {
      const target = focus.current.map((id) => document.getElementById(id)).find(Boolean);
      (target ?? feedback.current)?.focus();
      focus.current = [];
    }
  }, [data, checking, refreshing, error, save.error]);
  function setDestination(id: string, choice?: string) {
    setDrafts((previous) => {
      const next = { ...previous };
      if (choice) next[id] = choice;
      else delete next[id];
      return next;
    });
  }
  function move(fields: Record<string, string>) {
    setSaved(false);
    const item = data?.items.find(
      (item) => item.kind === fields.kind && String(item.number) === fields.number,
    );
    const column = data?.items.filter((card) => card.column === item?.column) ?? [];
    const next = item && column[column.indexOf(item) + 1];
    save.send(fields, () => {
      const id = fields.kind + "-" + fields.number;
      setDestination(id);
      focus.current = [id, ...(next ? [keyFor(next)] : []), item?.column ?? "triage"];
      setSaved(true);
      retry();
    });
  }
  return (
    <>
      <Link to={root + "/projects"}>All projects</Link>
      <div className="heading">
        <h1>{data?.name ?? "Project"}</h1>
        <button disabled={save.pending || refreshing} onClick={retry}>
          Refresh board
        </button>
      </div>
      <LeaveGuard active={writer && save.locked} />
      <div tabIndex={-1} ref={feedback}>
        {error && <Problem error={error} retry={retry} />}
        {((!data && !error) || refreshing) && <Loading>Loading board</Loading>}
        {writer && !checking && (
          <>
            {save.pending && <Loading>Updating board</Loading>}
            <WriteProblem {...save} />
            {save.attempt && !save.pending && (
              <button onClick={() => move(save.attempt!.payload)}>Retry board change</button>
            )}
            {saved && !refreshing && !error && (
              <p className="notice" role="status">
                Change confirmed. Showing the current board.
              </p>
            )}
          </>
        )}
      </div>
      {data && (
        <>
          {writer && (
            <div hidden={checking}>
              <Picker root={root} disabled={locked} generation={board.generation} move={move} />
            </div>
          )}
          <div className="board">
            {columns.map((column) => {
              const items = data.items.filter((item) => item.column === column);
              return (
                <section key={column} aria-labelledby={column}>
                  <h2 id={column} tabIndex={-1}>
                    {labels[column]} <span className="subtle">{items.length}</span>
                  </h2>
                  {!items.length && <p className="subtle">No items</p>}
                  {items.map((item) => {
                    const id = keyFor(item);
                    const title = kinds[item.kind] + " #" + item.number;
                    return (
                      <article key={id} id={id} tabIndex={-1} className="panel project-card">
                        <div className="subtle">
                          {title} ·{" "}
                          {board.legacy && item.kind === "pull" ? "state unknown" : item.state}
                        </div>
                        <Link to={root + "/" + item.kind + "s/" + item.number}>
                          <strong>{item.title}</strong>
                        </Link>
                        {writer && (
                          <CardAction
                            item={item}
                            title={title}
                            locked={locked}
                            move={move}
                            column={drafts[id] ?? item.column}
                            setColumn={(value) =>
                              setDestination(id, value === item.column ? undefined : value)
                            }
                          />
                        )}
                      </article>
                    );
                  })}
                </section>
              );
            })}
          </div>
        </>
      )}
    </>
  );
}
function Destinations() {
  return columns.map((value) => (
    <option key={value} value={value}>
      {labels[value]}
    </option>
  ));
}

function Picker({
  root,
  disabled,
  move,
  generation,
}: {
  root: string;
  disabled: boolean;
  move: Move;
  generation: number;
}) {
  const [kind, setKind] = useState("issue");
  const [number, setNumber] = useState("");
  const [manual, setManual] = useState(false);
  const { data, error, retry, legacy } = useRead(
    root + "/project-targets?kind=" + kind,
    targets,
    false,
    String(generation),
    { withLifecycle: true },
  );
  const overflow = error?.code === "limit_exceeded";
  const byNumber = manual || overflow;
  const selected = byNumber || data?.items.some((item) => String(item.number) === number);
  return (
    <form
      className="panel toolbar row picker"
      onSubmit={(e) => {
        e.preventDefault();
        if (!disabled && selected && positiveId.test(number))
          move({ kind, number, column: String(new FormData(e.currentTarget).get("column")) });
      }}
    >
      <label>
        Item type
        <select
          value={kind}
          disabled={disabled}
          onChange={(e) => {
            setKind(e.target.value);
            setNumber("");
          }}
        >
          <option value="issue">Issue</option>
          <option value="pull">Pull request</option>
        </select>
      </label>
      {byNumber ? (
        <label>
          Item number
          <input
            required
            inputMode="numeric"
            pattern="[1-9][0-9]{0,17}"
            disabled={disabled}
            value={number}
            onChange={(e) => setNumber(e.target.value)}
          />
        </label>
      ) : (
        <label>
          Title or number
          <select
            disabled={disabled || !data?.items.length}
            value={selected ? number : ""}
            onChange={(e) => setNumber(e.target.value)}
          >
            <option value="">
              {data
                ? data.items.length
                  ? "Choose an item"
                  : "No items available"
                : error
                  ? "Unavailable"
                  : "Loading…"}
            </option>
            {data?.items.map((item) => (
              <option key={item.number} value={item.number}>
                #{item.number} · {item.title} (
                {legacy && item.kind === "pull" ? "state unknown" : item.state})
              </option>
            ))}
          </select>
        </label>
      )}
      <label>
        Destination
        <select name="column" disabled={disabled}>
          <Destinations />
        </select>
      </label>
      <button disabled={disabled || !selected || !positiveId.test(number)} className="primary">
        Add or move
      </button>
      {!overflow && (
        <button
          type="button"
          disabled={disabled}
          onClick={() => {
            setManual(!manual);
            setNumber("");
          }}
        >
          {manual ? "Choose by title" : "Enter number"}
        </button>
      )}
      {error && (
        <Problem error={error} retry={overflow ? undefined : retry}>
          Enter the item number instead.
        </Problem>
      )}
    </form>
  );
}

function CardAction({
  column,
  setColumn,
  item,
  title,
  locked,
  move,
}: {
  column: string;
  setColumn: (column: string) => void;
  item: Card;
  title: string;
  locked: boolean;
  move: Move;
}) {
  const { checking } = useContext(Access);
  return (
    <form
      className="row"
      hidden={checking}
      onSubmit={(e) => {
        e.preventDefault();
        if (!locked && column !== item.column)
          move({ kind: item.kind, number: String(item.number), column });
      }}
    >
      <select
        aria-label={"Column for " + title}
        name="column"
        value={column}
        onChange={(e) => setColumn(e.target.value)}
        disabled={locked}
      >
        <Destinations />
        <option value="none">Remove</option>
      </select>
      <button aria-label={"Apply change to " + title} disabled={locked || column === item.column}>
        Apply
      </button>
    </form>
  );
}
