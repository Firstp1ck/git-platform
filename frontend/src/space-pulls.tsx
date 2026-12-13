import { useContext, useState } from "react";
import { Link, useParams } from "react-router";
import { ArrowRight, GitPullRequest } from "lucide-react";
import { Access, ack, branches, positiveId, useRead, useWrite, validLength } from "./api";
import {
  changesRequested,
  currentReview,
  manages,
  opened,
  spacePull,
  spacePulls,
  writes,
  type Space,
  type SpacePull,
} from "./spaces";
import { useAudience, useSpaceDraft, useSpaceDestination } from "./space-decision";
import { CopyValue, Loading, Missing, Problem, Timestamp, WriteProblem } from "./ui";

type Props = { path: string; data: Space };
export function SpacePulls({ path, data }: Props) {
  const pulls = path + "/pulls";
  const { generation } = useContext(Access);
  const list = useRead(pulls, spacePulls, false, null, { version: generation });
  return (
    <section className="space-panel panel pad stack">
      <div className="row">
        <h2>Private pull requests</h2>
        {writes(data.role) && (
          <Link className="button primary push" to={pulls + "/new"}>
            New private pull request
          </Link>
        )}
      </div>
      {list.error ? (
        <Problem error={list.error} retry={list.retry} />
      ) : !list.data ? (
        <Loading>Loading private pull requests</Loading>
      ) : !list.data.items.length ? (
        <span>No private reviews yet.</span>
      ) : (
        list.data.items.map((pr) => (
          <article className="space-record row" key={pr.number}>
            <GitPullRequest />
            <div>
              <Link to={pulls + "/" + pr.number}>{pr.title}</Link>
              <div className="subtle">
                #{pr.number} · {pr.state} · {pr.author} · <Timestamp date={pr.created_at} />
              </div>
            </div>
            <span className="push row">
              <code>{pr.head}</code>
              <ArrowRight />
              <code>{pr.base}</code>
            </span>
          </article>
        ))
      )}
    </section>
  );
}

export function NewSpacePull({ path, data }: Props) {
  const allowed = writes(data.role);
  const { generation } = useContext(Access);
  const branchesList = useRead(allowed ? path + "/branches" : null, branches, false, null, {
    version: generation,
  });
  const create = useWrite(path + "/pulls", opened, true, allowed);
  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const [source, setSource] = useState("");
  const [target, setTarget] = useState("");
  const destination = useSpaceDestination();
  useSpaceDraft(create.locked || !!title || !!body);
  const tips = branchesList.data?.items ?? [];
  const head = tips.find((b) => b.name === source);
  const base = tips.find((b) => b.name === target);
  const audience = useAudience(data, !!title || !!body || !!source || !!target, !!create.attempt);
  if (!allowed) return <p role="alert">Contributor access is required to propose changes.</p>;
  const ready =
    !audience.blocked &&
    head &&
    base &&
    head !== base &&
    title.trim() &&
    validLength(title, 200) &&
    validLength(body, 16000);
  const done = (result: { number: number }) => destination(path + "/pulls/" + result.number);
  return (
    <form
      className="space-panel panel pad stack form-page"
      autoComplete="off"
      onSubmit={(e) => {
        e.preventDefault();
        if (ready)
          create.send(
            {
              base: base.name,
              head: head.name,
              base_oid: base.oid,
              head_oid: head.oid,
              title,
              body,
              version: String(data.version),
            },
            done,
          );
      }}
    >
      <h2>New private pull request</h2>
      <span>
        Only the people in {data.name} can review these changes. Merging updates the private base
        only.
      </span>
      {branchesList.error ? (
        <Problem error={branchesList.error} retry={branchesList.retry} />
      ) : !branchesList.data ? (
        <Loading>Checking both tips</Loading>
      ) : tips.length < 2 ? (
        <span>
          Push two distinct private branches first. <Link to={path + "/code"}>Open Code</Link>
        </span>
      ) : null}
      <fieldset disabled={create.locked} className="stack">
        <div className="pair">
          <label>
            Head branch
            <select required value={source} onChange={(e) => setSource(e.target.value)}>
              <option value="">Select changes</option>
              {tips.map((b) => (
                <option key={b.name}>{b.name}</option>
              ))}
            </select>
            {head && <code>{head.oid}</code>}
          </label>
          <label>
            Base branch
            <select required value={target} onChange={(e) => setTarget(e.target.value)}>
              <option value="">Select target</option>
              {tips.map((b) => (
                <option key={b.name}>{b.name}</option>
              ))}
            </select>
            {base && <code>{base.oid}</code>}
          </label>
        </div>
        {source && target === source && (
          <span role="alert">Choose different private branches.</span>
        )}
        <label>
          Title
          <input required value={title} onChange={(e) => setTitle(e.target.value)} />
        </label>
        <label>
          Description
          <textarea value={body} onChange={(e) => setBody(e.target.value)} />
        </label>
        <span className="hint">
          Up to 200 characters for the title and 16,000 for the description.
        </span>
      </fieldset>
      {audience.warning}
      <WriteProblem {...create} />
      <div className="actions">
        <Link to={path + "/pulls"}>Cancel</Link>
        {create.attempt ? (
          <button
            type="button"
            disabled={create.pending}
            onClick={() => create.send(create.attempt!.payload, done)}
          >
            Retry original submission
          </button>
        ) : (
          <button className="primary" disabled={!ready || create.pending}>
            {create.pending ? "Creating…" : "Create private pull request"}
          </button>
        )}
      </div>
    </form>
  );
}

export function PrivateReview({ path, data }: Props) {
  const { number = "" } = useParams();
  const { generation } = useContext(Access);
  const root = path + "/pulls/" + number;
  const valid = positiveId.test(number);
  const read = useRead(valid ? root : null, spacePull, true, null, { version: generation });
  if (!valid) return <Missing />;
  if (!read.data)
    return read.error ? (
      <Problem error={read.error} retry={read.retry} />
    ) : (
      <Loading>Loading private review</Loading>
    );
  const pr = read.data;
  if (String(pr.number) !== number) return <p role="alert">This review is unavailable.</p>;
  return (
    <>
      {read.error && <Problem error={read.error} retry={read.retry} />}
      {read.refreshing && <Loading>Checking private review</Loading>}
      <div hidden={!!read.error || read.refreshing}>
        <div className="space-columns">
          <section className="space-panel panel pad stack">
            <div className="row">
              <h2>{pr.title}</h2>
              <span className="space-role">
                #{pr.number} · {pr.state}
              </span>
            </div>
            <span>
              {pr.author} · <Timestamp date={pr.created_at} /> · Generation {pr.generation}
            </span>
            <div className="space-text">{pr.body}</div>
            <div className="row">
              <code>{pr.head}</code>
              <ArrowRight />
              <code>{pr.base}</code>
            </div>
            {pr.head_oid && pr.base_oid && pr.patch !== null ? (
              <>
                <div className="row subtle">
                  Head <CopyValue label="head commit" value={pr.head_oid} short /> Base{" "}
                  <CopyValue label="base commit" value={pr.base_oid} short />
                </div>
                <strong>Changed files · {pr.files.length}</strong>
                {pr.files.map((file) => (
                  <code key={file}>{file}</code>
                ))}
                <pre className="space-code">{pr.patch || "No differences."}</pre>
              </>
            ) : (
              <p role="alert">
                Comparison unavailable. Check the branches, then refresh this space.
              </p>
            )}
          </section>
          <section className="space-panel panel pad stack">
            <h2>Conversation</h2>
            {pr.comments.map((comment) => (
              <article className="space-record" key={comment.id}>
                <strong>
                  {comment.author} · {comment.action.replaceAll("_", " ")}
                </strong>{" "}
                <Timestamp date={comment.created_at} />
                {!currentReview(pr, comment) && <div className="subtle">Earlier revision</div>}
                <div className="space-text">{comment.body}</div>
              </article>
            ))}
            <ReviewActions
              data={data}
              root={root}
              pr={pr}
              refresh={read.retry}
              disabled={!!read.error || read.refreshing}
            />
          </section>
        </div>
      </div>
    </>
  );
}

function ReviewActions({
  data,
  pr,
  root,
  refresh,
  disabled,
}: {
  data: Space;
  pr: SpacePull;
  root: string;
  refresh: () => void;
  disabled: boolean;
}) {
  const { user } = useContext(Access);
  const [body, setBody] = useState("");
  const revision = [data.version, pr.generation, pr.base_oid, pr.head_oid].join("/");
  const [mergeRevision, setMerge] = useState("");
  const merge = revision === mergeRevision;
  const [saved, setSaved] = useState("");
  const update = useWrite(root + "/actions", ack, true);
  const manager = manages(data.role);
  const author = user === pr.author && writes(data.role);
  const open = pr.state === "open";
  const available = !!pr.head_oid && !!pr.base_oid && pr.patch !== null;
  const blocked = changesRequested(pr)
    ? "Current reviews request changes."
    : data.rules.some((r) => r.active && r.branch === pr.base)
      ? "Pause the rule on the destination before merging."
      : "";
  const audience = useAudience(data, !!body || update.locked, !!update.attempt);
  const stale = update.error?.code === "revision_changed";
  const locked = disabled || !available || update.locked || stale || audience.blocked;
  const valid = validLength(body, 16000);
  useSpaceDraft(!!body || update.locked);
  function done() {
    setBody("");
    setMerge("");
    setSaved("Private review updated.");
    refresh();
  }
  function send(action: string) {
    if (locked) return;
    setSaved("");
    update.send(
      {
        action,
        body: ["merge", "close", "reopen"].includes(action) ? "" : body,
        version: String(data.version),
        generation: String(pr.generation),
        base_oid: pr.base_oid!,
        head_oid: pr.head_oid!,
      },
      done,
    );
  }
  return (
    <>
      {saved && <span role="status">{saved}</span>}
      {audience.warning}
      <WriteProblem {...update} />
      {stale && (
        <button
          onClick={() => {
            update.clearError();
            setMerge("");
            refresh();
          }}
        >
          Refresh comparison
        </button>
      )}
      {update.pending && <Loading>Updating review</Loading>}
      {update.attempt && (
        <button
          disabled={update.pending}
          onClick={() => update.send(update.attempt!.payload, done)}
        >
          Retry original action
        </button>
      )}
      {data.role !== "viewer" && open && (
        <>
          <label>
            Comment
            <textarea
              autoComplete="off"
              value={body}
              disabled={locked || merge}
              onChange={(e) => {
                setBody(e.target.value);
                setSaved("");
              }}
            />
          </label>
          {!valid && <p role="alert">Use at most 16,000 characters.</p>}
          <div className="row">
            <button
              className="primary"
              disabled={locked || merge || !valid || !body.trim()}
              onClick={() => send("comment")}
            >
              Post comment
            </button>
            {user !== pr.author && (
              <>
                <button disabled={locked || merge || !valid} onClick={() => send("approve")}>
                  Approve
                </button>
                <button
                  disabled={locked || merge || !valid || !body.trim()}
                  onClick={() => send("request_changes")}
                >
                  Request changes
                </button>
              </>
            )}
          </div>
        </>
      )}
      {(manager || author) && pr.state !== "merged" && (
        <div className="row">
          <button
            disabled={locked || merge || !!body}
            onClick={() => send(open ? "close" : "reopen")}
          >
            {open ? "Close" : "Reopen"} pull request
          </button>
          {manager &&
            open &&
            (blocked ? (
              <span>{blocked}</span>
            ) : merge ? (
              <div className="stack notice">
                <span>
                  Merge {pr.head} into {pr.base} in {data.name}? This only updates the private
                  branch.
                </span>
                <div className="row">
                  <button disabled={update.locked} onClick={() => setMerge("")}>
                    Cancel
                  </button>
                  <button disabled={locked} onClick={() => send("merge")}>
                    Confirm private merge
                  </button>
                </div>
              </div>
            ) : (
              <button disabled={locked || !!body} onClick={() => setMerge(revision)}>
                Merge privately
              </button>
            ))}
        </div>
      )}
    </>
  );
}
