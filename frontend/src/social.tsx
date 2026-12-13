import { useContext, useEffect, useRef, useState } from "react";
import { Link, useLocation, useNavigate, useSearchParams } from "react-router";
import { Access, ack, type Repo, useRead, useWrite } from "./api";
import { unsupported } from "./automation";
import { community } from "./community";
import { created, social } from "./discovery";
import { CopyValue, Loading, Problem, WriteProblem } from "./ui";

export function Social({
  current,
  root,
  denied,
  setDenied,
}: {
  current: Repo;
  root: string;
  denied: boolean;
  setDenied: (value: boolean) => void;
}) {
  const { user, generation, checking } = useContext(Access);
  const { data, error, retry } = useRead(
    checking ? null : root + "/social",
    social,
    false,
    String(generation),
  );
  const location = useLocation();
  const [query] = useSearchParams();
  const upstream = data?.source;
  const policy = useRead(
    user === current.owner && upstream?.visibility === "public"
      ? "/repos/" + upstream.id + "/community"
      : null,
    community,
    false,
    null,
    { version: generation, related: true },
  );
  const star = useWrite(root + "/star", ack, true, !!user && (!data || data.can_star));
  const fork = useWrite(root + "/forks", created, true, !!user && (!data || data.can_fork));
  const [name, setName] = useState<string>();
  const restoreStar = useRef(false);
  const navigate = useNavigate();
  const trigger = useRef<HTMLButtonElement>(null);
  const starTrigger = useRef<HTMLButtonElement>(null);
  const field = useRef<HTMLInputElement>(null);
  const opened = useRef(false);
  const visited = useRef("");
  useEffect(() => {
    if (
      location.hash === "#fork" &&
      visited.current !== location.key &&
      data?.can_fork &&
      !checking
    ) {
      visited.current = location.key;
      setName((previous) => previous ?? fork.attempt?.payload.name ?? current.name);
    }
  }, [location, data, checking, current.name, fork.attempt]);
  useEffect(() => {
    if (name !== undefined && !opened.current) field.current?.select();
    if (name === undefined && opened.current) trigger.current?.focus();
    opened.current = name !== undefined;
  }, [name]);
  useEffect(() => {
    if (data && !data.can_fork) setName(undefined);
  }, [data]);
  useEffect(() => {
    if (restoreStar.current && data && !checking) {
      restoreStar.current = false;
      starTrigger.current?.focus({ preventScroll: true });
    }
  }, [data, checking]);
  if (checking) return null;
  if (error)
    return (
      <Problem error={error} retry={retry}>
        Could not check stars and fork access.
      </Problem>
    );
  if (!data) return <Loading>Checking stars and forks</Loading>;
  const count = data.stars + (data.stars === 1 ? " star" : " stars");
  const member = user && current.role !== "visitor";
  const source = data.source;
  const unpins = data.starred && user !== current.owner && current.visibility === "public";
  const overflow = fork.error?.code === "limit_exceeded";
  return (
    <div className="social">
      <div className="row">
        {source && (
          <span>
            Forked from{" "}
            <Link to={"/repos/" + source.id}>
              {source.owner}/{source.name}
            </Link>
          </span>
        )}
        {source && policy.data?.can_propose && (
          <Link
            className="button"
            to={"/repos/" + source.id + "/pulls/new?fork=1"}
            state={{ user, source: current.id, head: query.get("ref") }}
          >
            Propose upstream
          </Link>
        )}
        <span role="status">
          {member ? (
            <Link to={root + "/stargazers"} aria-label={"Stargazers · " + count}>
              {count}
            </Link>
          ) : (
            count
          )}
        </span>
        {user && data.can_star ? (
          <button
            ref={starTrigger}
            disabled={star.pending}
            aria-describedby={!data.starred ? "star-privacy" : unpins ? "unpin" : undefined}
            onClick={() => {
              star.send(
                star.attempt?.payload ?? { state: data.starred ? "unstarred" : "starred" },
                () => {
                  restoreStar.current = true;
                  retry();
                },
              );
            }}
          >
            {star.pending
              ? "Saving…"
              : star.attempt
                ? "Retry star change"
                : data.starred
                  ? "Unstar"
                  : "Star"}
          </button>
        ) : (
          data.starred && <strong>Starred</strong>
        )}
        {user && data.can_fork && (
          <button
            id="fork"
            ref={trigger}
            aria-expanded={name !== undefined}
            disabled={fork.pending}
            onClick={() => {
              setDenied(false);
              fork.clearError();
              setName(
                name === undefined ? (fork.attempt?.payload.name ?? current.name) : undefined,
              );
            }}
          >
            Fork
          </button>
        )}
        {user && data.can_star && unpins && (
          <span className="subtle" id="unpin">
            Unstarring also removes this project from your profile pins.
          </span>
        )}
        {user && data.can_star && !data.starred && (
          <span className="subtle" id="star-privacy">
            Members can see your username when you star this repository.
          </span>
        )}
      </div>
      {source && policy.error && !unsupported(policy.error) && (
        <Problem error={policy.error} retry={policy.retry}>
          Could not check upstream participation.
        </Problem>
      )}
      {user && data.can_star && <WriteProblem {...star} />}
      {denied && (
        <p className="notice" role="alert">
          Fork unavailable. Check <Link to="/account">pending forks on Account</Link> to release a
          reserved name.
        </p>
      )}
      {source && (
        <div className="row remote">
          In your clone{" "}
          <CopyValue
            label="upstream command"
            value={"git remote add upstream " + source.clone_url}
          />
        </div>
      )}
      {user && data.can_fork && name !== undefined && (
        <form
          className="panel pad stack reveal"
          onKeyDown={(e) => {
            if (e.key === "Escape" && !fork.locked) setName(undefined);
          }}
          onSubmit={(e) => {
            e.preventDefault();
            if (!overflow)
              fork.send(
                fork.attempt?.payload ?? { name },
                (result) => navigate("/repos/" + result.id),
                (error) => {
                  if (error.code === "forbidden") setDenied(true);
                },
              );
          }}
        >
          <h2>
            Private fork · {user}/{name}
          </h2>
          <label>
            Fork name
            <input
              ref={field}
              required
              pattern="[a-z0-9][a-z0-9_\-]{0,63}"
              autoComplete="off"
              spellCheck={false}
              autoCapitalize="none"
              readOnly={fork.locked}
              value={name}
              onChange={(e) => {
                setName(e.target.value);
                fork.clearError();
              }}
            />
          </label>
          <span className="hint">
            Use 1–64 lowercase letters, digits, underscores or hyphens. Start with a letter or
            digit.
          </span>
          <span>
            Copy branches and tags only. Your copy stays independent even if the source becomes
            private.
          </span>
          <WriteProblem {...fork} />
          {(fork.error || fork.attempt) && (
            <span>
              {overflow
                ? "The pack exceeds 64 MiB. Cancel the pending fork to release its name. "
                : "Check Repositories for a completed copy or recover a pending name on Account. "}
              <Link to="/account">Pending forks on Account</Link>
            </span>
          )}
          <div className="row">
            {!overflow && (
              <button className="primary" disabled={fork.pending}>
                {fork.pending
                  ? "Creating fork…"
                  : fork.attempt
                    ? "Retry fork"
                    : "Create private fork"}
              </button>
            )}
            <button
              type="button"
              disabled={fork.pending}
              onClick={() => {
                setName(undefined);
                fork.clearError();
              }}
            >
              {fork.attempt ? "Close" : "Cancel"}
            </button>
          </div>
        </form>
      )}
    </div>
  );
}
