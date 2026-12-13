import { useEffect, useRef, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router";
import { ack, type Reservation, pendingForks, useRead, useWrite, validLength } from "./api";
import { created, profile } from "./discovery";
import { cursor, pageLink } from "./routes";
import { CopyValue, Loading, Problem, WriteProblem } from "./ui";

export function Biography({ user, dirty }: { user: string; dirty: (value: boolean) => void }) {
  const { data, error, retry } = useRead("/people/" + user, profile);
  const save = useWrite("/account/profile", ack, true);
  const [draft, setDraft] = useState<string>();
  const [saved, setSaved] = useState(false);
  const bio = draft ?? data?.bio ?? "";
  const valid = validLength(bio, 500);
  useEffect(
    () => dirty(save.locked || (draft !== undefined && bio !== data?.bio)),
    [save.locked, draft, bio, data, dirty],
  );
  return (
    <section className="panel pad stack">
      <div className="row">
        <h2>Public profile</h2>
        <Link className="push" to="/account/pins">
          Edit pins
        </Link>
        <Link to={"/people/" + user}>View profile</Link>
      </div>
      {error ? (
        <Problem error={error} retry={retry} />
      ) : !data ? (
        <Loading>Loading biography</Loading>
      ) : (
        <form
          className="stack"
          onSubmit={(e) => {
            e.preventDefault();
            if (valid)
              save.send(save.attempt?.payload ?? { bio }, () => {
                setDraft(undefined);
                setSaved(true);
                retry();
              });
          }}
        >
          <label htmlFor="bio">Biography</label>
          <textarea
            id="bio"
            autoComplete="off"
            rows={3}
            value={bio}
            aria-describedby="bio-limit"
            aria-invalid={!valid}
            readOnly={save.locked}
            onChange={(e) => {
              setDraft(e.target.value);
              save.clearError();
              setSaved(false);
            }}
          />
          <span className="hint" id="bio-limit" role={!valid ? "alert" : undefined}>
            Anyone who can view your profile can read this. Public pins can make your profile, your
            current biography and future edits visible to anyone. {Array.from(bio).length} / 500
            characters. Leave blank to clear.
          </span>
          <WriteProblem {...save} />
          {saved && <span role="status">Biography saved. Showing the current profile.</span>}
          <button
            className="primary"
            disabled={!valid || save.pending || (!save.attempt && data.bio === bio)}
          >
            {save.pending ? "Saving…" : save.attempt ? "Retry biography" : "Save biography"}
          </button>
        </form>
      )}
    </section>
  );
}

export function PendingForks({
  user,
  refreshMemberships,
}: {
  user: string;
  refreshMemberships: () => void;
}) {
  const [params] = useSearchParams();
  const before = cursor(params, "forkBefore");
  const { data, error, retry } = useRead(
    "/account/forks" + (before ? "?before=" + before : ""),
    pendingForks,
  );
  const [message, setMessage] = useState("");
  const title = useRef<HTMLHeadingElement>(null);
  function refresh(note: string) {
    setMessage(note);
    retry();
    refreshMemberships();
    title.current?.focus();
  }
  return (
    <section className="panel pad stack">
      <div className="row">
        <h2 ref={title} tabIndex={-1}>
          Pending forks
        </h2>
        <button className="push" onClick={() => refresh("")}>
          Refresh forks
        </button>
      </div>
      <span>
        Completed copies appear in <Link to="/">Repositories</Link>. Cancel a pending fork to
        release its name.
      </span>
      {message && <span role="status">{message}</span>}
      {error ? (
        <Problem error={error} retry={retry} />
      ) : !data ? (
        <Loading>Loading pending forks</Loading>
      ) : !data.items.length ? (
        <span>No pending forks on this page.</span>
      ) : (
        data.items.map((item) => (
          <Pending key={item.id} user={user} item={item} refresh={refresh} />
        ))
      )}
      <nav className="row" aria-label="Pending fork pages">
        {before && <Link to={pageLink("/account", params, null, "forkBefore")}>Newest</Link>}
        {data?.next && (
          <Link className="button push" to={pageLink("/account", params, data.next, "forkBefore")}>
            Older
          </Link>
        )}
      </nav>
    </section>
  );
}

function Pending({
  user,
  item,
  refresh,
}: {
  user: string;
  item: Reservation;
  refresh: (note: string) => void;
}) {
  const { id, name, source, request_id } = item;
  const cancel = useWrite("/account/forks/" + id + "/cancel", ack, true);
  const fork = useWrite("/repos/" + source?.id + "/forks", created);
  const navigate = useNavigate();
  const [confirm, setConfirm] = useState(false);
  const [typed, setTyped] = useState("");
  const trigger = useRef<HTMLButtonElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const opened = useRef(false);
  useEffect(() => {
    if (confirm) input.current?.focus();
    else if (opened.current) trigger.current?.focus();
    opened.current = confirm;
  }, [confirm]);
  function close() {
    if (cancel.locked) return;
    setConfirm(false);
    setTyped("");
    cancel.clearError();
  }
  const overflow = fork.error?.code === "limit_exceeded";
  return (
    <div className="record stack">
      <strong>
        {user}/{name}
      </strong>
      {source ? (
        <>
          <span>
            From{" "}
            <Link to={"/repos/" + source.id}>
              {source.owner}/{source.name}
            </Link>
          </span>
          {!overflow && (
            <CopyValue
              label={"retry command for " + name}
              value={
                "python3.13 cli/gp.py repo fork " +
                source.id +
                " " +
                name +
                " --request-id " +
                request_id
              }
            />
          )}
        </>
      ) : (
        <span>Source unavailable. You can still cancel this reservation.</span>
      )}
      {fork.error && (
        <Problem error={fork.error}>
          {overflow
            ? "The pack exceeds 64 MiB. Cancel this fork to release the name."
            : "Check Repositories for a completed copy before retrying."}
        </Problem>
      )}
      {confirm ? (
        <form
          className="stack"
          onKeyDown={(e) => {
            if (e.key === "Escape") close();
          }}
          onSubmit={(e) => {
            e.preventDefault();
            if (typed === name)
              cancel.send(
                cancel.attempt?.payload ?? { name },
                () => refresh("Cancellation confirmed."),
                (problem) => {
                  if (problem.code === "not_found" || problem.code === "forbidden")
                    refresh("Reservation unavailable. Check Repositories for a completed copy.");
                },
              );
          }}
        >
          <label>
            Type {name} to release this name
            <input
              required
              autoComplete="off"
              ref={input}
              value={typed}
              readOnly={cancel.locked}
              onChange={(e) => setTyped(e.target.value)}
            />
          </label>
          <WriteProblem {...cancel} />
          <div className="row">
            <button type="button" disabled={cancel.locked} onClick={close}>
              Keep fork
            </button>
            <button className="danger" disabled={typed !== name || cancel.pending}>
              {cancel.pending
                ? "Cancelling…"
                : cancel.attempt
                  ? "Retry cancellation"
                  : "Confirm cancellation"}
            </button>
          </div>
        </form>
      ) : (
        <div className="row">
          {source && !overflow && (
            <button
              disabled={fork.pending}
              onClick={() =>
                fork.send(
                  { name, request_id },
                  (result) => navigate("/repos/" + result.id),
                  (problem) => {
                    if (
                      [
                        "repository_not_found",
                        "forbidden",
                        "request_id_conflict",
                        "not_found",
                      ].includes(problem.code)
                    )
                      refresh(
                        "Fork unavailable. Check the current reservations or cancel a pending name.",
                      );
                  },
                )
              }
            >
              {fork.pending ? "Creating fork…" : "Retry fork"}
            </button>
          )}
          <button
            className="danger"
            ref={trigger}
            disabled={fork.pending}
            onClick={() => setConfirm(true)}
          >
            Cancel fork
          </button>
        </div>
      )}
    </div>
  );
}
