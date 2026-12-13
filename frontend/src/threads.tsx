import { useContext, useEffect, useRef, useState } from "react";
import { Link } from "react-router";
import {
  Access,
  type Failure,
  issues,
  message,
  type Revision,
  type Thread,
  thread,
  useRead,
  useWrite,
} from "./api";
import { bodyHint, useChange, validBody } from "./collaboration";
import { type Selection } from "./diff";
import { CopyValue, Person, Loading, Problem, Timestamp, WriteProblem } from "./ui";

export function sameTips(a: Revision, b: Revision) {
  return a.base_oid === b.base_oid && a.head_oid === b.head_oid;
}
export function threadLink(root: string, id: number) {
  return root + "?tab=discussion&thread=" + id;
}

type Anchor = Selection & Revision & { path: string };
export function useLineDraft(
  root: string,
  revision: Revision | undefined,
  refresh: () => void,
  conflict: (problem: Failure) => void,
  permitted: boolean,
  generation?: number,
) {
  const [reselect, setReselect] = useState(false);
  const [anchor, setAnchor] = useState<Anchor & { generation?: number }>();
  const [body, setBody] = useState("");
  const [validation, setValidation] = useState("");
  const [saved, setSaved] = useState<number>();
  const write = useWrite(root + "/threads", thread, true, permitted);
  useEffect(() => {
    if (!permitted) {
      setAnchor(undefined);
      setBody("");
      setSaved(undefined);
      setValidation("");
    }
  }, [permitted]);
  const field = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    if (anchor) field.current?.focus();
  }, [anchor]);
  function select(value: Anchor) {
    if (write.locked) return;
    setReselect(false);
    setAnchor({ ...value, generation });
    setSaved(undefined);
    setValidation("");
    write.clearError();
  }
  const stale =
    anchor &&
    (reselect || !revision || anchor.generation !== generation || !sameTips(anchor, revision));
  const composer = anchor ? (
    <form
      className="panel pad stack line-draft"
      onSubmit={(e) => {
        e.preventDefault();
        if (stale && !write.attempt) return;
        if (!validBody(body)) return setValidation(bodyHint);
        const { path, side, line, base_oid, head_oid } = anchor;
        write.send(
          write.attempt?.payload ?? { path, side, line: String(line), base_oid, head_oid, body },
          (item) => {
            setSaved(item.id);
            setAnchor(undefined);
            setBody("");
            refresh();
          },
          (problem) => {
            conflict(problem);
            if (problem.code === "revision_changed" || problem.code === "comparison_unavailable")
              setReselect(true);
            if (problem.code === "not_found") refresh();
          },
        );
      }}
    >
      <div className="row">
        <h2>New thread</h2>
        <Location item={anchor} />
      </div>
      <Excerpt item={anchor} />
      {stale && !write.attempt && (
        <p role="status" className="notice">
          Select a line from the refreshed patch to use this draft.
        </p>
      )}
      <label>
        Thread message
        <textarea
          ref={field}
          rows={3}
          readOnly={write.locked}
          value={body}
          onChange={(e) => {
            setBody(e.target.value);
            setValidation("");
            write.clearError();
          }}
        />
      </label>
      {validation && <span role="alert">{validation}</span>}
      <WriteProblem attempt={write.attempt} error={reselect ? undefined : write.error} />
      <div className="actions">
        <button
          type="button"
          disabled={write.locked}
          onClick={() => {
            setBody("");
            setAnchor(undefined);
          }}
        >
          Discard draft
        </button>
        <button className="primary" disabled={write.pending || (!!stale && !write.attempt)}>
          {write.pending ? "Posting…" : write.attempt ? "Retry thread" : "Start thread"}
        </button>
      </div>
    </form>
  ) : (
    saved && (
      <p role="status" className="notice">
        Thread posted. <Link to={threadLink(root, saved)}>View thread</Link>
      </p>
    )
  );
  return { composer, select, locked: write.locked, dirty: !!body || write.locked };
}

function Location({ item }: { item: Anchor }) {
  return (
    <span className="row">
      <code>
        <bdi>{item.path}</bdi>
      </code>
      <strong className={item.side}>
        {item.side === "old" ? "Old" : "New"} line {item.line}
      </strong>
      <CopyValue
        short
        label="line revision"
        value={item.side === "old" ? item.merge_base_oid : item.head_oid}
      />
    </span>
  );
}
function Excerpt({ item }: { item: Selection }) {
  return <code className={"excerpt " + item.side}>{item.excerpt || <em>Blank line</em>}</code>;
}

export function LinkedIssues({ root, repo }: { root: string; repo: number }) {
  const { data, error, retry } = useRead(root + "/issues", issues);
  if (error)
    return (
      <Problem error={error} retry={retry}>
        Could not load linked issues.
      </Problem>
    );
  if (!data) return <Loading>Loading linked issues</Loading>;
  return data.items.length ? (
    <section className="panel pad">
      <h2>Linked issues</h2>
      {data.items.map((item) => (
        <div className="row" key={item.number}>
          <Link to={"/repos/" + repo + "/issues/" + item.number}>
            #{item.number} {item.title}
          </Link>
          <span className="subtle">{item.state}</span>
        </div>
      ))}
    </section>
  ) : null;
}

export function Conversation({
  root,
  item,
  revision,
  fileLink,
  canManage,
  canComment,
  permitted,
  updating,
  refresh,
  target,
  dirty,
}: {
  root: string;
  item: Thread;
  revision?: Revision;
  fileLink?: string;
  canManage: boolean;
  canComment: boolean;
  permitted: boolean;
  updating: boolean;
  refresh: () => void;
  target: boolean;
  dirty: (id: number, value: boolean) => void;
}) {
  const { user } = useContext(Access);
  const path = root + "/threads/" + item.id;
  const reply = useWrite(path + "/replies", message, true, permitted);
  const [text, setText] = useState("");
  const [posted, setPosted] = useState(false);
  const [error, setError] = useState("");
  const article = useRef<HTMLElement>(null);
  const [writing, setWriting] = useState(false);
  const field = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    if (!permitted) {
      setText("");
      setWriting(false);
      setError("");
      reply.clearError();
    }
  }, [permitted]);
  const canResolve = permitted && (canManage || user === item.author);
  const state = useChange(
    refresh,
    (problem) => {
      if (problem.code === "not_found" || problem.code === "forbidden") refresh();
    },
    canResolve,
  );
  const unsent = !!text || reply.locked || state.locked;
  useEffect(() => {
    if (!unsent) return;
    dirty(item.id, true);
    return () => dirty(item.id, false);
  }, [item.id, dirty, unsent]);
  useEffect(() => {
    if (target) {
      article.current?.focus({ preventScroll: true });
      article.current?.scrollIntoView({ block: "start" });
    }
  }, [target]);
  useEffect(() => {
    if (writing) field.current?.focus();
  }, [writing]);
  const open = item.state === "open";
  return (
    <article
      ref={article}
      className={"panel pad conversation" + (target ? " targeted" : "")}
      tabIndex={-1}
    >
      <div className="row">
        <Link to={threadLink(root, item.id)}>Thread #{item.id}</Link>
        <strong>{open ? "Open" : "Resolved"}</strong>
        {!revision ? (
          <span className="subtle">Original revision · comparison unavailable</span>
        ) : (
          !sameTips(item, revision) && <strong className="old">Outdated</strong>
        )}
        {fileLink && (
          <Link className="push" to={fileLink}>
            View current file
          </Link>
        )}
      </div>
      <Location item={item} />
      <Excerpt item={item} />
      <div className="row subtle">
        From <CopyValue label="thread source ID" value={item.head_oid} short />
        into <CopyValue label="thread target ID" value={item.base_oid} short />
        {item.merge_base_oid !== item.base_oid && (
          <>
            Comparison base{" "}
            <CopyValue label="thread comparison base" value={item.merge_base_oid} short />
          </>
        )}
      </div>
      {[item, ...item.replies].map((message) => (
        <div key={message === item ? "root" : message.id} className="message">
          <div className="row">
            <strong>
              <Person user={message.author} />
            </strong>
            <Timestamp date={message.created_at} />
          </div>
          <p>{message.body}</p>
        </div>
      ))}
      {canComment && state.feedback}
      <div className="row">
        {canComment && !writing && (
          <button
            onClick={() => {
              setWriting(true);
              setPosted(false);
            }}
          >
            Reply
          </button>
        )}
        {posted && <span role="status">Reply posted.</span>}
        {canComment && canResolve && (
          <button
            className="push"
            disabled={state.locked || updating}
            onClick={() =>
              state.change(
                path + "/state",
                { state: open ? "resolved" : "open" },
                open ? "resolve thread" : "reopen thread",
              )
            }
          >
            {open ? "Resolve thread" : "Reopen thread"}
          </button>
        )}
      </div>
      {canComment && writing && (
        <form
          className="stack"
          onSubmit={(e) => {
            e.preventDefault();
            if (!validBody(text)) return setError(bodyHint);
            reply.send(
              reply.attempt?.payload ?? { body: text },
              () => {
                setPosted(true);
                setText("");
                setWriting(false);
                refresh();
              },
              (problem) => {
                if (problem.code === "not_found") refresh();
              },
            );
          }}
        >
          <label>
            Reply to thread #{item.id}
            <textarea
              rows={3}
              ref={field}
              readOnly={reply.locked}
              value={text}
              onChange={(e) => {
                setText(e.target.value);
                reply.clearError();
                setError("");
              }}
            />
          </label>
          {error && <span role="alert">{error}</span>}
          <WriteProblem {...reply} />
          <div className="actions">
            <button
              type="button"
              disabled={reply.locked}
              onClick={() => {
                setWriting(false);
                setText("");
                setError("");
                reply.clearError();
              }}
            >
              Discard reply
            </button>
            <button className="primary" disabled={reply.pending}>
              {reply.pending ? "Posting…" : reply.attempt ? "Retry reply" : "Post reply"}
            </button>
          </div>
        </form>
      )}
    </article>
  );
}
