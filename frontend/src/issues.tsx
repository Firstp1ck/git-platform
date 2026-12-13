import { useContext, useEffect, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router";
import { CircleCheck, CircleDot, Plus } from "lucide-react";
import {
  Access,
  issue,
  issues,
  message,
  positiveId,
  pulls,
  summary,
  type Issue,
  type Repo,
  useRead,
  useWrite,
  validLength,
} from "./api";
import { Attribution, useDeclaration } from "./declaration";
import { DiscussionFiles, messageTarget } from "./files";
import { bodyHint, useChange, validBody } from "./collaboration";
import { LeaveGuard, Person, Loading, Missing, Problem, Timestamp, WriteProblem } from "./ui";

function IssueState({ state }: { state: Issue["state"] }) {
  return (
    <span className={"row state " + state}>
      {state === "open" ? (
        <>
          <CircleDot />
          Open
        </>
      ) : (
        <>
          <CircleCheck />
          Closed
        </>
      )}
    </span>
  );
}

export function Issues({
  root,
  canCreate,
  member,
}: {
  root: string;
  canCreate: boolean;
  member: boolean;
}) {
  const list = root + "/issues";
  const { data, error, retry } = useRead(list, issues);
  const [params] = useSearchParams();
  const value = params.get("state");
  const state = value === "closed" || value === "all" ? value : "open";
  const level = params.get("level") === "top" ? "top" : "all";
  const items = data?.items.filter(
    (item) => (state === "all" || item.state === state) && (level === "all" || !item.parent),
  );
  return (
    <>
      <div className="heading">
        <h1>Issues</h1>
        {member && (
          <Link className="push" to={root + "/contributions"}>
            Declared contributions
          </Link>
        )}
        {canCreate && (
          <Link className="button primary" to={list + "/new"}>
            <Plus /> New issue
          </Link>
        )}
      </div>
      <section className="panel">
        <div className="toolbar row">
          <nav className="choices" aria-label="Issue state">
            {["open", "closed", "all"].map((item) => (
              <Link
                key={item}
                aria-current={item === state ? "page" : undefined}
                to={list + "?state=" + item + "&level=" + level}
              >
                {item[0]!.toUpperCase() + item.slice(1)}
              </Link>
            ))}
          </nav>
          <nav className="choices push" aria-label="Issue hierarchy">
            {["all", "top"].map((item) => (
              <Link
                key={item}
                aria-current={item === level ? "page" : undefined}
                to={list + "?state=" + state + "&level=" + item}
              >
                {item === "all" ? "All levels" : "Top level"}
              </Link>
            ))}
          </nav>
        </div>
        {error ? (
          <Problem error={error} retry={retry} />
        ) : !items ? (
          <Loading>Loading issues</Loading>
        ) : !data?.items.length ? (
          <div className="empty">
            <CircleDot />
            <h2>No issues yet</h2>
            {canCreate && <p>Open an issue to report a problem or propose a change.</p>}
          </div>
        ) : !items.length ? (
          <div className="empty">
            <h2>No issues match these filters</h2>
            <Link to={list + "?state=all&level=all"}>Show all issues</Link>
          </div>
        ) : (
          items.map((item) => (
            <div className="entry row" key={item.number}>
              <IssueState state={item.state} />
              <div>
                <Link to={list + "/" + item.number}>
                  <strong>
                    #{item.number} {item.title}
                  </strong>
                </Link>
                <div className="row subtle">
                  <Person user={item.author} /> · <Timestamp date={item.created_at} />
                  {item.parent && " · Child of #" + item.parent}
                </div>
              </div>
            </div>
          ))
        )}
      </section>
    </>
  );
}

export function NewIssue({ root }: { root: string }) {
  const list = root + "/issues";
  const create = useWrite(list, summary, true);
  const navigate = useNavigate();
  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const [validation, setValidation] = useState("");
  const [created, setCreated] = useState<number>();
  const declaration = useDeclaration(root, { title, body }, create.locked);
  useEffect(() => {
    if (created) navigate(list + "/" + created, { replace: true });
  }, [created, list, navigate]);
  return (
    <section className="form-page">
      <h1>New issue</h1>
      <form
        className="panel pad stack"
        onSubmit={(e) => {
          e.preventDefault();
          if (!title.trim() || !validLength(title, 200))
            return setValidation("Enter a title of up to 200 characters.");
          if (!validLength(body, 4000))
            return setValidation("Shorten the description to 4,000 characters or fewer.");
          setValidation("");
          if (declaration.enabled) return declaration.submit();
          create.send(create.attempt?.payload ?? { title, body }, (data) =>
            setCreated(data.number),
          );
        }}
        onChange={() => {
          setValidation("");
          create.clearError();
        }}
      >
        <label>
          Title
          <input
            required
            value={title}
            readOnly={declaration.locked}
            onChange={(e) => setTitle(e.target.value)}
          />
        </label>
        <label>
          Description
          <textarea
            rows={7}
            value={body}
            readOnly={declaration.locked}
            onChange={(e) => setBody(e.target.value)}
          />
        </label>
        {validation && (
          <p className="problem" role="alert">
            {validation}
          </p>
        )}
        {declaration.panel}
        <WriteProblem {...create} />
        <LeaveGuard
          active={
            !created &&
            !declaration.created &&
            (!!title || !!body || declaration.enabled || declaration.locked)
          }
        />
        <div className="actions">
          <Link to={list}>Cancel</Link>
          {declaration.enabled ? (
            declaration.button
          ) : (
            <button className="primary" disabled={create.pending}>
              {create.pending ? "Creating…" : create.attempt ? "Retry creation" : "Create issue"}
            </button>
          )}
        </div>
      </form>
    </section>
  );
}

export function IssuePage({ repo }: { repo: Repo }) {
  const { number } = useParams();
  if (!number || !positiveId.test(number)) return <Missing />;
  return <Detail key={number} root={"/repos/" + repo.id} number={number} repo={repo} />;
}

function Detail({ root, number, repo }: { repo: Repo; root: string; number: string }) {
  const { checking } = useContext(Access);
  const canManage = repo.can_push;
  const canComment = repo.can_collaborate;
  const [fileDirty, setFileDirty] = useState(false);
  const path = root + "/issues/" + number;
  const { data, error, retry, refreshing } = useRead(path, issue, true);
  const options = useRead(root + "/issues", issues, true);
  const prs = useRead(root + "/pulls", pulls, true);
  const post = useWrite(path + "/comments", message, true);
  const [body, setBody] = useState("");
  const [validation, setValidation] = useState("");
  const [posted, setPosted] = useState(false);
  function refresh() {
    retry();
    options.retry();
    prs.retry();
  }
  const [stateAction, setStateAction] = useState(false);
  const management = useChange(
    refresh,
    (problem) => {
      if (["not_found", "forbidden", "relationship_conflict"].includes(problem.code)) refresh();
    },
    canManage,
  );
  if (!data)
    return error ? (
      <Problem error={error} retry={retry}>
        <Link to={root + "/issues"}>Back to issues</Link>
      </Problem>
    ) : (
      <Loading>Loading issue</Loading>
    );
  const open = data.state === "open";
  const locked = !!checking || management.locked || refreshing || !!error;
  return (
    <>
      <div className="heading">
        <div className="row">
          <h1>
            <span className="subtle">#{number}</span> {data.title}
          </h1>
          <IssueState state={data.state} />
        </div>
        {canManage && (
          <button
            disabled={locked}
            onClick={() => {
              setStateAction(true);
              management.change(
                path + "/state",
                { state: open ? "closed" : "open" },
                open ? "close issue" : "reopen issue",
              );
            }}
          >
            {open ? "Close issue" : "Reopen issue"}
          </button>
        )}
      </div>
      <LeaveGuard active={fileDirty || !!body || post.locked || management.locked} within={path} />
      {stateAction && management.feedback}
      {refreshing && <Loading>Updating issue</Loading>}
      {error && (
        <Problem error={error} retry={retry}>
          The issue below may be out of date.
        </Problem>
      )}
      <div className="issue-layout">
        <div className="discussion">
          <article className="panel pad">
            <div className="row">
              <strong>
                <Person user={data.author} />
              </strong>
              <Attribution path={path} />
              <Timestamp date={data.created_at} />
            </div>
            <p>{data.body || "No description provided."}</p>
          </article>
          {data.comments.map((item) => (
            <article key={item.id} className="panel pad">
              <div className="row">
                <strong>
                  <Person user={item.author} />
                </strong>
                <Timestamp date={item.created_at} />
              </div>
              <p>{item.body}</p>
            </article>
          ))}
          {canComment && (
            <form
              className="stack panel pad"
              onSubmit={(e) => {
                e.preventDefault();
                if (!validBody(body)) return setValidation(bodyHint);
                post.send(
                  post.attempt?.payload ?? { body },
                  () => {
                    setBody("");
                    setPosted(true);
                    retry();
                  },
                  (problem) => {
                    if (problem.code === "not_found") retry();
                  },
                );
              }}
            >
              <div>
                <label htmlFor="issue-comment">Comment</label>
                <textarea
                  id="issue-comment"
                  rows={4}
                  value={body}
                  readOnly={post.locked}
                  onChange={(e) => {
                    setBody(e.target.value);
                    setPosted(false);
                    setValidation("");
                    post.clearError();
                  }}
                />
              </div>
              {validation && <span role="alert">{validation}</span>}
              <WriteProblem {...post} />
              <div className="actions">
                {posted && <span role="status">Comment posted.</span>}
                <button
                  className="primary"
                  disabled={checking || post.pending || (!!error && !post.attempt)}
                >
                  {post.pending ? "Posting…" : post.attempt ? "Retry comment" : "Post comment"}
                </button>
              </div>
            </form>
          )}
          <DiscussionFiles
            path={path}
            repo={repo}
            dirty={setFileDirty}
            targets={[
              { target: "issue", target_id: data.number, description: data.title },
              ...data.comments.map((item) => messageTarget("issue_comment", item)),
            ]}
          />
        </div>
        <aside className="panel stack pad relations">
          <h2>Relationships</h2>
          {!stateAction && management.feedback}
          {options.error && (
            <Problem error={options.error} retry={options.retry}>
              Could not load issue titles.
            </Problem>
          )}
          {prs.error && (
            <Problem error={prs.error} retry={prs.retry}>
              Could not load pull requests.
            </Problem>
          )}
          <Relationships
            key={data.parent ?? "none"}
            root={root}
            item={data}
            issues={options.data?.items}
            pulls={prs.data?.items}
            canManage={canManage}
            locked={locked}
            change={(path, fields, label) => {
              setStateAction(false);
              management.change(path, fields, label);
            }}
          />
        </aside>
      </div>
    </>
  );
}

const labels = { parent: "Child of", blocks: "Blocks", pull: "Related pull request" };
type Kind = keyof typeof labels;
type Target = { number: number; title: string };
function Relationships({
  root,
  item,
  issues,
  pulls,
  canManage,
  locked,
  change,
}: {
  root: string;
  item: Issue;
  issues?: Target[];
  pulls?: Target[];
  canManage: boolean;
  locked: boolean;
  change: ReturnType<typeof useChange>["change"];
}) {
  const [relation, setKind] = useState<Kind>(item.parent ? "blocks" : "parent");
  const [filter, setFilter] = useState("");
  const [target, setTarget] = useState("");
  const path = (source: number) => root + "/issues/" + source + "/links";
  const groups: [string, Kind, number[], boolean][] = [
    ["Child of", "parent", item.parent ? [item.parent] : [], false],
    ["Parent of", "parent", item.children, true],
    ["Blocks", "blocks", item.blocks, false],
    ["Blocked by", "blocks", item.blocked_by, true],
    ["Related pull request", "pull", item.pulls, false],
  ];
  const options = relation === "pull" ? pulls : issues;
  const term = filter.trim().toLowerCase();
  const choices = options?.filter(
    (entry) =>
      (relation === "pull"
        ? !item.pulls.includes(entry.number)
        : entry.number !== item.number &&
          (relation !== "blocks" || !item.blocks.includes(entry.number))) &&
      ("#" + entry.number + " " + entry.title).toLowerCase().includes(term),
  );
  const selected = choices?.find((entry) => String(entry.number) === target);
  return (
    <>
      {!groups.some(([, , ids]) => ids.length) && (
        <span className="subtle">No relationships yet.</span>
      )}
      {groups.map(([label, kind, ids, inverse]) => {
        const isPull = kind === "pull";
        const titles = new Map(
          (isPull ? pulls : issues)?.map((entry) => [entry.number, entry.title]),
        );
        return (
          ids.length > 0 && (
            <div key={label}>
              <strong>{label}</strong>
              {ids.map((id) => (
                <div className="edge" key={id}>
                  <Link to={root + (isPull ? "/pulls/" + id + "?tab=discussion" : "/issues/" + id)}>
                    #{id} {titles.get(id)}
                  </Link>
                  {canManage && (
                    <button
                      disabled={locked}
                      type="button"
                      aria-label={"Remove " + label + " #" + id}
                      onClick={() =>
                        change(
                          path(inverse ? id : item.number),
                          {
                            kind,
                            action: "remove",
                            target: String(inverse ? item.number : id),
                          },
                          "removing " + label + " #" + id,
                        )
                      }
                    >
                      Remove
                    </button>
                  )}
                </div>
              ))}
            </div>
          )
        );
      })}
      {canManage && (
        <form
          className="stack"
          onSubmit={(e) => {
            e.preventDefault();
            if (!selected || locked) return;
            change(
              path(item.number),
              { kind: relation, action: "add", target },
              "adding " + labels[relation] + " #" + target,
            );
          }}
        >
          <div>
            <label htmlFor="relation">Relationship</label>
            <select
              id="relation"
              disabled={locked}
              value={relation}
              onChange={(e) => {
                setKind(e.target.value as Kind);
                setFilter("");
                setTarget("");
              }}
            >
              {Object.entries(labels).map(([key, label]) => (
                <option key={key} value={key} disabled={key === "parent" && !!item.parent}>
                  {label}
                </option>
              ))}
            </select>
          </div>
          <label>
            Filter by title or number
            <input
              type="search"
              value={filter}
              disabled={locked}
              onChange={(e) => {
                setFilter(e.target.value);
                setTarget("");
              }}
            />
          </label>
          <div>
            <label htmlFor="target">{relation === "pull" ? "Pull request" : "Issue"}</label>
            <select
              id="target"
              required
              value={selected ? target : ""}
              disabled={locked || !choices?.length}
              onChange={(e) => setTarget(e.target.value)}
            >
              <option value="" disabled>
                {!choices
                  ? "Targets unavailable"
                  : choices.length
                    ? "Choose a target"
                    : "No available matches"}
              </option>
              {choices?.map((entry) => (
                <option key={entry.number} value={entry.number}>
                  #{entry.number} {entry.title}
                </option>
              ))}
            </select>
          </div>
          {selected && (
            <span>
              #{item.number} · {labels[relation]} #{selected.number} {selected.title}
            </span>
          )}
          <button disabled={locked || !selected}>Add relationship</button>
        </form>
      )}
    </>
  );
}
