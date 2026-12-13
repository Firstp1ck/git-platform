import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { useNavigate } from "react-router";
import type { z } from "zod";
import { Access, Failure, useWrite, useRead, session, type Repo } from "./api";
import { confirmed, plan, type Decision, type Space } from "./spaces";
import { CopyValue, LeaveGuard, Loading, Problem, Timestamp, WriteProblem } from "./ui";

type Preview = <K extends keyof Decision>(action: K, input: Decision[K], space?: string) => void;
const Decisions = createContext<Preview | null>(null);
export function usePreview() {
  const preview = useContext(Decisions);
  if (!preview) throw new Error("Missing decision context");
  return preview;
}
const Destination = createContext<(url: string) => void>(() => {});
export function useSpaceDestination() {
  return useContext(Destination);
}
const Drafts = createContext<((delta: number) => void) | null>(null);
export function useSpaceDraft(active: boolean) {
  const count = useContext(Drafts);
  useEffect(() => {
    if (active && count) {
      count(1);
      return () => count(-1);
    }
  }, [active, count]);
}

// A draft belongs to the audience visible when editing began. Preserve a
// pending receipt verbatim even if a refresh changes the current audience.
export function useAudience(data: Space, active: boolean, retry: boolean) {
  const [accepted, accept] = useState(data.version);
  useEffect(() => {
    if (!active) accept(data.version);
  }, [data.version, active]);
  const changed = active && accepted !== data.version;
  return {
    blocked: changed && !retry,
    warning: changed && (
      <div role="alert" className="notice stack">
        <strong>Audience or rules changed since version {accepted}.</strong>
        <span>
          Current readers · {Array.from(new Set(data.members.map((m) => m.user))).join(", ")}
        </span>
        {retry ? (
          <span>Retry checks your original request with its previous version.</span>
        ) : (
          <button type="button" onClick={() => accept(data.version)}>
            Use current readers and rules
          </button>
        )}
      </div>
    ),
  };
}

const labels: Record<keyof Decision, string> = {
  mode: "mode change",
  scope: "public scope",
  acknowledge: "public destination",
  delegate: "co-maintainer change",
  create: "space creation",
  invite: "invitation",
  consent: "write consent",
  remove: "removal",
  restore: "owner-only restore",
  publisher: "publisher change",
  copy: "file copy",
  rule: "automatic publication",
  pause: "pause",
};

const Saved = createContext<(message: string) => void>(() => {});
export function PrivateBoundary({
  children,
  checking,
}: {
  children: ReactNode;
  checking: boolean;
}) {
  const access = useContext(Access);
  const [blocked, setBlocked] = useState<Failure>();
  const [saved, setSaved] = useState("");
  const [reset, setReset] = useState(0);
  const [drafts, setDrafts] = useState(0);
  const [destination, setDestination] = useState("");
  const navigate = useNavigate();
  useEffect(() => {
    if (destination) navigate(destination, { replace: destination.includes("/pulls/") });
  }, [destination, navigate]);
  const count = useCallback((delta: number) => setDrafts((n) => n + delta), []);
  const { fail, checkPermissions } = access;
  const [away, setAway] = useState(document.hidden);
  useEffect(() => {
    function changed() {
      setAway(document.hidden);
      if (!document.hidden) checkPermissions?.();
    }
    document.addEventListener("visibilitychange", changed);
    return () => document.removeEventListener("visibilitychange", changed);
  }, [checkPermissions]);
  const privateFail = useCallback(
    (problem: Failure) => {
      if (
        problem.status === 401 ||
        problem.code === "csrf_failed" ||
        problem.code === "repository_not_found"
      )
        fail(problem);
      else if (problem.write && problem.code === "space_changed" && problem.status === 409)
        checkPermissions?.();
      else if (
        [403, 404, 410].includes(problem.status ?? 0) ||
        ["forbidden", "not_found", "file_removed", "mode_changed"].includes(problem.code)
      ) {
        setBlocked(problem);
        setSaved("");
      }
    },
    [fail, checkPermissions],
  );
  const account = useRead("/session", session, true, null, { version: access.generation });
  const changed = account.data && account.data.user !== access.user;
  useEffect(() => {
    if (changed) fail(new Failure("auth_required", "The active account changed."));
  }, [changed, fail]);
  if (changed) return <Loading>Checking account</Loading>;
  const busy =
    !!access.checking || checking || away || account.refreshing || !!account.error || !account.data;
  function refresh() {
    setBlocked(undefined);
    setReset((n) => n + 1);
    checkPermissions?.();
  }
  return (
    <Access.Provider value={{ ...access, fail: privateFail, checking: busy }}>
      {account.error && <Problem error={account.error} retry={account.retry} />}
      {!account.data && !account.error && <Loading>Checking account</Loading>}
      {account.data &&
        (blocked ? (
          <Problem error={blocked} retry={refresh}>
            Private content cleared.
          </Problem>
        ) : (
          <Destination.Provider value={setDestination}>
            <Drafts.Provider value={count}>
              <LeaveGuard
                active={!destination && drafts > 0}
                message="Leaving clears this private draft and any one-time secret or pending request ID. A submission may still finish."
              />
              {saved && (
                <p className="notice" role="status">
                  {saved}
                </p>
              )}
              <div hidden={busy} key={reset}>
                <Saved.Provider
                  value={(message) => {
                    setSaved(message);
                    refresh();
                  }}
                >
                  {children}
                </Saved.Provider>
              </div>
            </Drafts.Provider>
          </Destination.Provider>
        ))}
    </Access.Provider>
  );
}

type Review = z.infer<typeof plan> & { action: keyof Decision; version: number };
export function DecisionPanel({
  repo,
  children,
  version,
}: {
  repo: Repo;
  children: ReactNode;
  version: number;
}) {
  const saved = useContext(Saved);
  const root = "/repos/" + repo.id;
  const { user, checking } = useContext(Access);
  const prepare = useWrite(root + "/space-preview", plan);
  const confirm = useWrite(root + "/space-confirm", confirmed, true);
  const [review, setReview] = useState<Review>();
  const [invalid, setInvalid] = useState(false);
  const [expired, setExpired] = useState(false);
  const setDestination = useSpaceDestination();
  const trigger = useRef<HTMLElement | null>(null);
  const panel = useRef<HTMLDivElement>(null);
  const attempt = confirm.attempt;
  const pending = prepare.pending || confirm.pending;
  const stale =
    !!review && (version !== review.version || review.project !== repo.owner + "/" + repo.name);
  useSpaceDraft(pending || !!review);
  useEffect(() => {
    if (review || prepare.error || invalid || confirm.error) panel.current?.focus();
  }, [review, prepare.error, invalid, confirm.error]);
  useEffect(() => {
    if (!review) return;
    const delay = Math.max(0, Date.parse(review.expires_at) - Date.now());
    const timer = setTimeout(() => setExpired(true), Math.min(delay, 900000));
    return () => clearTimeout(timer);
  }, [review]);
  const preview: Preview = (action, input, space = "") => {
    if (checking || review || pending) return;
    trigger.current = document.activeElement as HTMLElement;
    setInvalid(false);
    setExpired(false);
    confirm.clearError();
    prepare.send({ action, space, input: JSON.stringify(input) }, (data) => {
      if (
        data.actor !== user ||
        data.project !== repo.owner + "/" + repo.name ||
        data.action !== action ||
        data.space !== (space || null)
      ) {
        setInvalid(true);
        return;
      }
      setReview({ ...data, action, version });
    });
  };
  function cancel() {
    if (pending || attempt) return;
    setReview(undefined);
    setInvalid(false);
    prepare.clearError();
    confirm.clearError();
    requestAnimationFrame(() => trigger.current?.focus());
  }
  function apply() {
    if (!review || (!attempt && (stale || expired || Date.parse(review.expires_at) <= Date.now())))
      return;
    confirm.send(attempt?.payload ?? { plan: review.plan, sha256: review.sha256 }, (result) => {
      if (review.action === "create" && result.space) {
        setReview(undefined);
        setDestination(root + "/spaces/" + result.space);
      } else
        saved("Confirmed " + labels[review.action] + ". Check the updated access and settings.");
    });
  }
  return (
    <Decisions.Provider value={preview}>
      <div
        ref={panel}
        tabIndex={-1}
        onKeyDown={(e) => {
          if (e.key === "Escape" && !e.nativeEvent.isComposing) cancel();
        }}
      >
        {prepare.pending && <Loading>Preparing a private preview</Loading>}
        {(prepare.error || invalid) && (
          <div className="stack">
            {prepare.error && <Problem error={prepare.error} />}
            {invalid && (
              <p role="alert">
                The preview does not match this account or destination. Refresh access and try
                again.
              </p>
            )}
            <button onClick={cancel}>Back to form</button>
          </div>
        )}
        {review && (
          <section className="space-panel panel pad stack" aria-label="Review change">
            <h2>Review {labels[review.action]}</h2>
            {stale ? (
              <p role="alert">
                Access or policy changed.{" "}
                {attempt
                  ? "Retry only to check the original receipt."
                  : "Cancel and review the current settings."}
              </p>
            ) : (
              <>
                <div>
                  Acting as <strong>{review.actor}</strong> in <strong>{review.project}</strong>
                  {review.space && (
                    <>
                      {" "}
                      · Space <code>{review.space}</code>
                    </>
                  )}
                </div>
                {review.action === "rule" && (
                  <strong className="problem">
                    Future matching files will become public in full without another prompt. A copy
                    can publish private text even if the original stays private.
                  </strong>
                )}
                {review.action === "invite" && (
                  <strong>
                    New readers can see all retained history, including deleted Git files, uploads
                    and conversations.
                  </strong>
                )}
                <ul className="space-details">
                  {review.details.map((line, i) => (
                    <li key={i}>{line}</li>
                  ))}
                </ul>
                <div>
                  <strong>Readers</strong> · {review.readers.join(", ") || "None listed"}
                </div>
                <div className="subtle">
                  Expires <Timestamp date={review.expires_at} /> · SHA-256{" "}
                  <CopyValue label="decision digest" value={review.sha256} />
                </div>
              </>
            )}
            <WriteProblem {...confirm} />
            {expired && !attempt && (
              <p role="alert">Preview expired. Return to the form for a fresh decision.</p>
            )}
            <div className="row">
              {!attempt && (
                <button disabled={pending} onClick={cancel}>
                  Cancel
                </button>
              )}
              <button
                className="primary"
                disabled={
                  pending || checking || (!attempt && (stale || expired || !!confirm.error))
                }
                onClick={apply}
              >
                {pending
                  ? "Confirming…"
                  : attempt
                    ? "Retry original confirmation"
                    : "Confirm " + labels[review.action]}
              </button>
            </div>
          </section>
        )}
      </div>
      <fieldset hidden={!!review} disabled={pending || checking || !!review}>
        {children}
      </fieldset>
    </Decisions.Provider>
  );
}
