import { useContext, useEffect, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router";
import { ArrowRight, GitPullRequest, Plus } from "lucide-react";
import { Access, branches, pull, pulls, type Repo, useRead, useWrite, validLength } from "./api";
import { ForkEntry, NewForkPull } from "./fork-pull";
import { useDeclaration } from "./declaration";
import { LeaveGuard, Person, Loading, Problem, Timestamp, WriteProblem } from "./ui";
export function newPullLink(repo: Repo, branch: string | null) {
  return (
    "/repos/" + repo.id + "/pulls/new" + (branch ? "?" + new URLSearchParams({ ref: branch }) : "")
  );
}

export function Pulls({ repo, member }: { repo: Repo; member: boolean }) {
  const root = "/repos/" + repo.id + "/pulls";
  const [query] = useSearchParams();
  const { data, error, retry } = useRead(root, pulls);
  return (
    <>
      <div className="heading">
        <h1>Pull requests</h1>
        {member && (
          <Link className="push" to={"/repos/" + repo.id + "/contributions"}>
            Declared contributions
          </Link>
        )}
        {repo.visibility === "public" && <ForkEntry repo={repo} base={query.get("ref")} />}
        {repo.can_push && (
          <Link className="button primary" to={newPullLink(repo, query.get("ref"))}>
            <Plus />
            New pull request
          </Link>
        )}
      </div>
      <section className="panel">
        {error ? (
          <Problem error={error} retry={retry} />
        ) : !data ? (
          <Loading>Loading pull requests</Loading>
        ) : !data.items.length ? (
          <div className="empty">
            <GitPullRequest />
            <h2>No pull requests yet</h2>
            <p>
              {!repo.can_push
                ? "Reviews will appear here."
                : "Push a topic branch to compare it with your target branch."}
            </p>
          </div>
        ) : (
          data.items.map((item) => (
            <div key={item.number} className="row entry pull">
              <GitPullRequest />
              <div>
                <Link to={root + "/" + item.number}>
                  <strong>
                    #{item.number} {item.title}
                  </strong>
                </Link>
                <div className="row subtle">
                  {item.state ?? "state unknown"} · <Person user={item.author} /> ·{" "}
                  <Timestamp date={item.created_at} />
                </div>
              </div>
              <span className="row push">
                <code>{item.head}</code>
                <ArrowRight />
                <code>{item.base}</code>
              </span>
            </div>
          ))
        )}
      </section>
    </>
  );
}

export function NewPull({ repo }: { repo: Repo }) {
  const [query] = useSearchParams();
  return query.get("fork") === "1" ? <NewForkPull repo={repo} /> : <OrdinaryPull repo={repo} />;
}
function OrdinaryPull({ repo }: { repo: Repo }) {
  const canCreate = repo.can_push;
  const { checking } = useContext(Access);
  const [hadAccess, setHadAccess] = useState(canCreate);
  useEffect(() => {
    if (canCreate) setHadAccess(true);
  }, [canCreate]);
  if (!canCreate && !hadAccess)
    return (
      <p className="notice">
        Only owners and writers can open pull requests.{" "}
        <Link to={"/repos/" + repo.id + "/pulls"}>Back to pull requests</Link>
      </p>
    );
  return (
    <div hidden={checking}>
      <PullForm id={repo.id} canCreate={canCreate && !checking} />
    </div>
  );
}
function PullForm({ id, canCreate }: { id: number; canCreate: boolean }) {
  const root = "/repos/" + id;
  const { data, error, retry } = useRead(root + "/branches", branches);
  const checking = useContext(Access).checking;
  const create = useWrite(root + "/pulls", pull, true, canCreate || checking);
  const navigate = useNavigate();
  const [query] = useSearchParams();
  const [source, setSource] = useState(query.get("ref"));
  const [target, setTarget] = useState<string | null>(null);
  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const [created, setCreated] = useState<number>();
  const names = data?.items.map((branch) => branch.name) ?? [];
  const defaultBase = names.includes("main") ? "main" : (names[0] ?? "");
  const base = target ?? defaultBase;
  const head = source ?? names.find((name) => name !== defaultBase) ?? defaultBase;
  const missing = data && [head, base].find((name) => name && !names.includes(name));
  const available = names.length >= 2 && names.includes(head) && names.includes(base);
  const [validation, setValidation] = useState("");
  const list = root + "/pulls";
  const declaration = useDeclaration(
    root,
    { title, body, base, head: available ? head : "" },
    create.locked,
    canCreate || checking,
  );
  useEffect(() => {
    if (created) navigate(list + "/" + created, { replace: true });
  }, [created, navigate, list]);
  function picker(label: string, value: string, set: (name: string) => void) {
    return (
      <div>
        <label htmlFor={label}>{label}</label>
        <select
          id={label}
          value={value}
          disabled={!data || declaration.locked}
          required
          onChange={(event) => {
            set(event.target.value);
            setValidation("");
            create.clearError();
          }}
        >
          {!names.includes(value) && (
            <option value={value} disabled>
              {value ? value + " (missing)" : "Select branch"}
            </option>
          )}
          {names.map((name) => (
            <option key={name}>{name}</option>
          ))}
        </select>
      </div>
    );
  }
  return (
    <section className="form-page">
      <h1>New pull request</h1>
      <form
        className="stack panel pad"
        onSubmit={(event) => {
          event.preventDefault();
          if (!canCreate) return;
          if (!create.attempt) {
            if (!available) return;
            if (head === base) return setValidation("Choose two different branches.");
            if (!title.trim() || !validLength(title, 200))
              return setValidation("Enter a title of up to 200 characters.");
            if (!validLength(body, 16000))
              return setValidation("Shorten the description to 16,000 characters or fewer.");
          }
          setValidation("");
          setTarget(base);
          setSource(head);
          if (declaration.enabled) return declaration.submit();
          create.send(create.attempt?.payload ?? { head, base, title, body }, (data) =>
            setCreated(data.number),
          );
        }}
      >
        {error ? (
          <Problem error={error} retry={retry} />
        ) : !data ? (
          <Loading>Loading branches</Loading>
        ) : (
          names.length < 2 && (
            <p className="notice">Push at least two branches before opening a pull request.</p>
          )
        )}
        {missing && (
          <p role="alert" className="problem">
            Branch <code>{missing}</code> no longer exists. Refresh branches or choose another
            branch.
          </p>
        )}
        <div className="pair">
          {picker("From", head, setSource)}
          {picker("Into", base, setTarget)}
        </div>
        <button
          type="button"
          disabled={declaration.locked}
          onClick={() => {
            if (data && names.length) {
              setSource(head);
              setTarget(base);
            }
            retry();
          }}
        >
          Refresh branches
        </button>
        <label>
          Title
          <input
            required
            value={title}
            readOnly={declaration.locked}
            onChange={(event) => setTitle(event.target.value)}
          />
        </label>
        <div>
          <label htmlFor="description">Description</label>
          <textarea
            id="description"
            rows={6}
            value={body}
            readOnly={declaration.locked}
            onChange={(event) => setBody(event.target.value)}
          />
        </div>
        {validation && (
          <p role="alert" className="problem">
            {validation}
          </p>
        )}
        {declaration.panel}
        {!checking && <WriteProblem {...create} />}
        <LeaveGuard
          active={
            !created &&
            !declaration.created &&
            (!!title || !!body || declaration.enabled || declaration.locked)
          }
        />
        <div className="actions">
          <Link to={list}>Cancel</Link>
          {canCreate ? (
            declaration.enabled ? (
              declaration.button
            ) : (
              <button
                className="primary"
                disabled={create.pending || (!create.attempt && !available)}
              >
                {create.pending
                  ? "Creating…"
                  : create.attempt
                    ? "Retry creation"
                    : "Create pull request"}
              </button>
            )
          ) : (
            !checking && <span role="status">Only writers and owners can submit this draft.</span>
          )}
        </div>
      </form>
    </section>
  );
}
