import { useContext, useEffect, useLayoutEffect, useRef, useState } from "react";
import { Link, useLocation, useNavigate, useParams, useSearchParams } from "react-router";
import { Check, MessagesSquare, Plus, RefreshCw } from "lucide-react";
import { Access, type Failure, positiveId, useRead, useWrite, validLength } from "./api";
import { unsupported } from "./automation";
import { bodyHint, useChange, validBody } from "./collaboration";
import {
  categories,
  category,
  type Community,
  openedTopic,
  replyReceipt,
  type Topic,
  topic,
  topics,
  topicState,
  useCommunity,
} from "./community";
import { cursor, signIn } from "./routes";
import {
  CopyValue,
  LeaveGuard,
  Loading,
  Missing,
  Pages,
  Person,
  Problem,
  Timestamp,
  WriteProblem,
} from "./ui";

function CommunityError({ error, retry }: { error: Failure; retry: () => void }) {
  return unsupported(error) ? (
    <p className="notice">Discussions are unavailable on this older server.</p>
  ) : (
    <Problem error={error} retry={retry} />
  );
}
function SignIn({ access, create = false }: { access: Community; create?: boolean }) {
  const location = useLocation();
  const { user } = useContext(Access);
  return !user && access.outside && access.visibility === "public" ? (
    <Link className="button" to={signIn(location)}>
      Sign in to {create ? "start a discussion" : "reply"}
    </Link>
  ) : (
    <span className="subtle">Posting is limited to eligible repository members.</span>
  );
}

function Categories({ filter = false }: { filter?: boolean }) {
  return (
    <>
      {filter && <option value="">All categories</option>}
      {Object.entries(categories).map(([value, label]) => (
        <option key={value} value={value}>
          {label}
        </option>
      ))}
    </>
  );
}
function replyCount(count: number) {
  return count === 1 ? "1 reply" : count + " replies";
}

export function Discussions({ root }: { root: string }) {
  const list = root + "/discussions";
  const access = useCommunity(root);
  const [query, setQuery] = useSearchParams();
  const { generation } = useContext(Access);
  const before = cursor(query);
  const kind = category.safeParse(query.get("category")).data;
  const state = topicState.safeParse(query.get("state")).data;
  const q = query.get("q")?.trim() ?? "";
  const [search, setSearch] = useState(q);
  const [selectedKind, setKind] = useState<string>(kind ?? "");
  const [selectedState, setState] = useState<string>(state ?? "");
  const [invalid, setInvalid] = useState(false);
  const submitted = useRef<string | undefined>(undefined);
  // Restore Back/Forward without replacing the field under the next keystroke.
  useLayoutEffect(() => {
    if (submitted.current !== query.toString()) {
      setSearch(q);
      setKind(kind ?? "");
      setState(state ?? "");
      setInvalid(false);
    }
    submitted.current = undefined;
  }, [query, q, kind, state]);
  const filters = new URLSearchParams();
  if (q) filters.set("q", q);
  if (kind) filters.set("category", kind);
  if (state) filters.set("state", state);
  const first = list + (filters.size ? "?" + filters : "");
  if (before) filters.set("before", before);
  const { data, error, retry } = useRead(
    unsupported(access.error) ? null : list + (filters.size ? "?" + filters : ""),
    topics,
    false,
    null,
    { version: generation },
  );
  return (
    <>
      <div className="heading">
        <h1>Discussions</h1>
        {access.data &&
          !access.paused &&
          (access.data.can_post ? (
            <Link className="button primary" to={list + "/new"}>
              <Plus />
              New discussion
            </Link>
          ) : (
            <SignIn access={access.data} create />
          ))}
      </div>
      {access.error && <CommunityError error={access.error} retry={access.retry} />}
      {!unsupported(access.error) && (
        <>
          <form
            className="filters row"
            onChange={() => setInvalid(false)}
            onSubmit={(e) => {
              e.preventDefault();
              const next = new URLSearchParams();
              for (const [field, raw] of new FormData(e.currentTarget)) {
                const value = String(raw).trim();
                if (field === "q" && !validLength(value, 100)) return setInvalid(true);
                if (value) next.set(field, value);
              }
              setSearch(search.trim());
              submitted.current = next.toString();
              setQuery(next);
            }}
          >
            <label>
              Search titles
              <input
                type="search"
                name="q"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                aria-invalid={invalid}
              />
            </label>
            <label>
              Category
              <select
                name="category"
                value={selectedKind}
                onChange={(e) => setKind(e.target.value)}
              >
                <Categories filter />
              </select>
            </label>
            <label>
              State
              <select name="state" value={selectedState} onChange={(e) => setState(e.target.value)}>
                <option value="">All states</option>
                <option value="open">Open</option>
                <option value="closed">Closed</option>
              </select>
            </label>
            <button>Filter</button>
            {!!filters.size && <Link to={list}>Clear filters</Link>}
            {invalid && <span role="alert">Search with up to 100 characters.</span>}
          </form>
          <section className="panel community-frame">
            {error ? (
              <CommunityError error={error} retry={retry} />
            ) : !data ? (
              <Loading>Loading discussions</Loading>
            ) : !data.items.length ? (
              <div className="empty">
                <MessagesSquare />
                <h2>{filters.size ? "No matching discussions" : "No discussions yet"}</h2>
                <p>
                  {filters.size
                    ? "Try a different title or clear the filters."
                    : "Questions, ideas and conversations will appear here."}
                </p>
              </div>
            ) : (
              data.items.map((item) => (
                <article className="entry row" key={item.number}>
                  <MessagesSquare />
                  <div>
                    <Link to={list + "/" + item.number}>
                      <strong>
                        #{item.number} {item.title ?? "Hidden discussion"}
                      </strong>
                    </Link>
                    <div className="subtle row">
                      {categories[item.category]} · {item.state} · <Person user={item.author} /> ·{" "}
                      <Timestamp date={item.created_at} />
                    </div>
                  </div>
                  <div className="row push">
                    {item.answer_id && (
                      <Link
                        className="answer-link"
                        to={list + "/" + item.number + "#reply-" + item.answer_id}
                      >
                        <Check /> Accepted answer
                      </Link>
                    )}
                    {replyCount(item.replies)}
                  </div>
                </article>
              ))
            )}
          </section>
          <Pages path={first} before={before} next={data?.next} label="Discussion pages" />
        </>
      )}
    </>
  );
}

export function NewDiscussion({ root }: { root: string }) {
  const { data, error, retry, paused } = useCommunity(root);
  const list = root + "/discussions";
  return (
    <section className="form-page">
      <Link to={list}>Discussions</Link>
      <h1>New discussion</h1>
      {error && <CommunityError error={error} retry={retry} />}
      {data ? (
        data.can_post ? (
          <Composer path={list} access={data} paused={paused} refresh={retry} />
        ) : (
          <SignIn access={data} create />
        )
      ) : (
        !error && <Loading>Checking participation</Loading>
      )}
    </section>
  );
}

type ComposerProps = {
  path: string;
  access: Community;
  paused: boolean;
  refresh: () => void;
  onReply?: (id: number) => void;
  unavailable?: boolean;
  dirty?: (value: boolean) => void;
};
function Composer({ path, access, paused, refresh, onReply, dirty, unavailable }: ComposerProps) {
  const reply = !!onReply;
  const post = useWrite<{ number: number } | { id: number }>(
    reply ? path + "/replies" : path,
    reply ? replyReceipt : openedTopic,
    true,
  );
  const [kind, setKind] = useState("general");
  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const [invalid, setInvalid] = useState("");
  const [created, setCreated] = useState<number>();
  const [audience, accept] = useState(access);
  const changed =
    audience.visibility_version !== access.visibility_version ||
    audience.visibility !== access.visibility;
  const navigate = useNavigate();
  useEffect(() => {
    if (created) navigate(path + "/" + created, { replace: true });
  }, [created, path, navigate]);
  const blocked = !post.attempt && (changed || unavailable);
  const frozen = post.locked || paused;
  const unsaved = !created && (!!body || !!title || post.locked);
  useEffect(() => {
    dirty?.(unsaved);
    return () => dirty?.(false);
  }, [dirty, unsaved]);
  if (unavailable && !unsaved) return null;
  function edit() {
    post.clearError();
    setInvalid("");
  }
  return (
    <form
      className="panel pad stack community-frame"
      onSubmit={(e) => {
        e.preventDefault();
        if (paused || blocked) return;
        if (!reply && (!title.trim() || !validLength(title, 200)))
          return setInvalid("Enter a title of up to 200 characters.");
        if (!validBody(body)) return setInvalid(bodyHint);
        setInvalid("");
        post.send(
          post.attempt?.payload ?? {
            ...(!reply && { category: kind, title }),
            body,
            visibility_version: String(access.visibility_version),
          },
          (result) => {
            if ("number" in result) setCreated(result.number);
            else {
              setBody("");
              onReply?.(result.id);
            }
          },
          (error) => {
            if (
              [
                "visibility_changed",
                "discussion_unavailable",
                "community_closed",
                "forbidden",
              ].includes(error.code)
            )
              refresh();
          },
        );
      }}
    >
      {!reply && <LeaveGuard active={unsaved} />}
      {!reply && (
        <>
          <label>
            Category
            <select
              value={kind}
              disabled={frozen}
              onChange={(e) => {
                edit();
                setKind(e.target.value);
              }}
            >
              <Categories />
            </select>
          </label>
          <label>
            Title
            <input
              required
              value={title}
              readOnly={frozen}
              onChange={(e) => {
                edit();
                setTitle(e.target.value);
              }}
            />
          </label>
        </>
      )}
      <label>
        {reply ? "Reply" : "Message"}
        <textarea
          rows={reply ? 4 : 7}
          value={body}
          required
          readOnly={frozen}
          onChange={(e) => {
            edit();
            setBody(e.target.value);
          }}
        />
      </label>
      <span className="hint">Plain text · up to 4,000 characters</span>
      <div className="notice">
        {access.visibility === "public"
          ? "Public · Anyone can read this discussion."
          : "Private · Only members can read this discussion. It becomes visible to everyone if the repository goes public."}
        {changed && !post.attempt && (
          <div role="alert" className="row">
            The audience changed. Review your draft before posting.
            <button type="button" disabled={paused} onClick={() => accept(access)}>
              Accept {access.visibility} audience
            </button>
          </div>
        )}
      </div>
      {invalid && <span role="alert">{invalid}</span>}
      <WriteProblem {...post} />
      <div className="actions">
        {!reply && <Link to={path}>Cancel</Link>}
        <button className="primary" disabled={paused || post.pending || blocked}>
          {post.pending
            ? "Posting…"
            : post.attempt
              ? "Retry original post"
              : reply
                ? "Post reply"
                : "Start discussion"}
        </button>
      </div>
    </form>
  );
}

export function DiscussionPage({ root }: { root: string }) {
  const { number } = useParams();
  if (!number || !positiveId.test(number)) return <Missing />;
  return <Discussion key={number} root={root} path={root + "/discussions/" + number} />;
}

function Discussion({ root, path }: { root: string; path: string }) {
  const { generation, checking } = useContext(Access);
  const access = useCommunity(root);
  const { data, error, retry, refreshing } = useRead(path, topic, true, null, {
    version: generation,
  });
  const { hash, key } = useLocation();
  const navigate = useNavigate();
  const [posted, setPosted] = useState<number>();
  const focused = useRef("");
  const [replyDirty, setReplyDirty] = useState(false);
  const controls = useChange(
    retry,
    (problem) => {
      if (problem.status === 409 || problem.status === 403 || problem.status === 404) retry();
    },
    !!(data?.can_answer || data?.can_moderate),
  );
  useEffect(() => {
    if (!data || refreshing || focused.current === key || !/^#reply-[1-9]\d{0,17}$/.test(hash))
      return;
    const target = document.getElementById(hash.slice(1));
    if (target) {
      focused.current = key;
      target.focus({ preventScroll: true });
      target.scrollIntoView({ block: "center" });
    }
  }, [data, hash, key, refreshing]);
  if (unsupported(access.error))
    return <CommunityError error={access.error!} retry={access.retry} />;
  if (!data)
    return error ? <Problem error={error} retry={retry} /> : <Loading>Loading discussion</Loading>;
  if (!path.endsWith("/" + data.number))
    return <p role="alert">The discussion number did not match.</p>;
  const paused = !!checking || refreshing || !!error || access.paused;
  const locked = paused || controls.locked;
  const open = data.state === "open";
  const action = (route: string, fields: Record<string, string>, label: string) => {
    setPosted(undefined);
    controls.change(path + "/" + route, { ...fields, version: String(data.version) }, label);
  };
  function moderation(item: Topic | Topic["messages"][number]) {
    if (!data?.can_moderate) return null;
    const id = "id" in item ? String(item.id) : "";
    const label = (item.hidden ? "Restore " : "Hide ") + (id ? "reply" : "discussion");
    const clears = !item.hidden && data.answer_id && (!id || String(data.answer_id) === id);
    return (
      <button
        disabled={locked || (!id && !item.hidden && replyDirty)}
        onClick={() => action("moderate", { reply_id: id, hidden: String(!item.hidden) }, label)}
      >
        {label}
        {clears ? " and clear answer" : ""}
      </button>
    );
  }
  return (
    <section className="discussion">
      <LeaveGuard active={replyDirty || controls.locked} within={path} />
      <div className="row">
        <Link to={root + "/discussions"}>Discussions</Link>
        <button
          className="push"
          disabled={checking || refreshing || controls.locked}
          onClick={retry}
        >
          <RefreshCw />
          Refresh discussion
        </button>
      </div>
      {error && <Problem error={error} retry={retry} />}
      {access.error && <CommunityError error={access.error} retry={access.retry} />}
      <article className="panel pad community-frame">
        <div className="row subtle">
          {categories[data.category]} · {open ? "Open" : "Closed"} · {replyCount(data.replies)}
          {data.answer_id && (
            <Link className="answer-link push" to={path + "#reply-" + data.answer_id}>
              <Check /> Accepted answer
            </Link>
          )}
        </div>
        <h1 className="topic-title">
          <span className="subtle">#{data.number}</span> {data.title ?? "Hidden discussion"}
        </h1>
        <div className="row">
          <Person user={data.author} />
          <Timestamp date={data.created_at} />
        </div>
        <p>{data.body ?? "A moderator hid this discussion."}</p>
        {data.can_moderate && (
          <div className="row">
            {!data.hidden && (
              <button
                disabled={locked || (open && replyDirty)}
                onClick={() =>
                  action("state", { state: open ? "closed" : "open" }, "change discussion state")
                }
              >
                {open ? "Close" : "Reopen"} discussion
              </button>
            )}
            {moderation(data)}
            {replyDirty && !data.hidden && open && (
              <span className="hint">
                Finish or clear your reply before closing or hiding this discussion.
              </span>
            )}
          </div>
        )}
      </article>
      {controls.feedback}
      {refreshing && <Loading>Refreshing discussion</Loading>}
      {posted && <span role="status">Reply posted.</span>}
      {data.messages.map((item) => {
        const selected = item.id === data.answer_id;
        const link = "reply-" + item.id;
        return (
          <article
            id={link}
            key={item.id}
            tabIndex={-1}
            aria-label={"Reply #" + item.id}
            className={"panel pad topic-reply" + (selected ? " accepted community-frame" : "")}
          >
            <div className="row">
              <Person user={item.author} />
              <Timestamp date={item.created_at} />
              <div className="row push">
                <Link to={path + "#" + link}>Reply #{item.id}</Link>
                <CopyValue
                  iconOnly
                  label={"link to reply #" + item.id}
                  value={window.location.origin + path + "#" + link}
                />
              </div>
              {selected && (
                <strong className="new">
                  <Check /> Accepted answer
                </strong>
              )}
            </div>
            <p>{item.body ?? "A moderator hid this reply."}</p>
            <div className="row">
              {open && data.category === "qna" && data.can_answer && !item.hidden && (
                <button
                  disabled={locked}
                  onClick={() =>
                    action("answer", { reply_id: selected ? "" : String(item.id) }, "change answer")
                  }
                >
                  {selected ? "Clear answer" : data.answer_id ? "Replace answer" : "Mark as answer"}
                </button>
              )}
              {moderation(item)}
            </div>
          </article>
        );
      })}
      {access.data &&
        (access.data.can_post && (data.can_reply || !open || data.hidden) ? (
          <Composer
            unavailable={!open || data.hidden || !data.can_reply}
            path={path}
            access={access.data}
            paused={locked}
            refresh={retry}
            dirty={setReplyDirty}
            onReply={(id) => {
              setPosted(id);
              retry();
              navigate(path + "#reply-" + id, { replace: true });
            }}
          />
        ) : open && !data.hidden ? (
          <SignIn access={access.data} />
        ) : null)}
      {!open && !data.hidden && <p className="notice">This discussion is closed to replies.</p>}
    </section>
  );
}
