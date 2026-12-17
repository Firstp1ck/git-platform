import { useContext, useEffect, useMemo, useRef, useState } from "react";
import { Link, useLocation, useParams } from "react-router";
import { Access, Failure, request, useRead, type Repo } from "./api";
import { keepsAttempt } from "./action-approval";
import {
  cachePage,
  cacheUsage,
  deletionReceipt,
  type CacheEntry,
  type CacheUsage,
} from "./action-caches";
import { Refresh } from "./actions";
import { visible } from "./automation";
import { cacheCursor, signIn } from "./routes";
import { CopyValue, LeaveGuard, Loading, Missing, Pages, Timestamp } from "./ui";
import "./actions-caches.css";

export function ActionCaches({ repo, allowed }: { repo: Repo; allowed: boolean }) {
  const { user, checking } = useContext(Access);
  const { search } = useLocation();
  const { id } = useParams();
  if (id !== String(repo.id)) return <Missing />;
  const actions = "/repos/" + repo.id + "/actions";
  const path = actions + "/caches";
  const before = cacheCursor(search);
  if (!allowed)
    return (
      <p role="alert">
        {user ? (
          "Only repository members can view caches. Refresh access to try again."
        ) : (
          <>
            Sign in as a repository member to view caches.{" "}
            <Link to={signIn({ pathname: path, search: before ? "?before=" + before : "" })}>
              Sign in
            </Link>
          </>
        )}
      </p>
    );
  // The repository keeps its last confirmed capabilities during routine checks.
  return (
    <Caches
      key={JSON.stringify([repo.id, user, repo.can_administer])}
      actions={actions}
      before={before}
      admin={repo.can_administer && !checking}
    />
  );
}

type Attempt = { target: CacheEntry; requestId: string };
type Outcome =
  | { phase: "pending"; attempt: Attempt }
  | { phase: "uncertain"; attempt: Attempt; message: string }
  | { phase: "failed"; id: number; message: string }
  | { phase: "done"; id: number };

function Caches({
  actions,
  before,
  admin,
}: {
  actions: string;
  before: string | null | undefined;
  admin: boolean;
}) {
  const path = actions + "/caches";
  const { checking, generation, csrf, fail, checkPermissions } = useContext(Access);
  const schema = useMemo(() => cachePage(before ?? null), [before]);
  const enabled = !checking && before !== undefined;
  const page = useRead(
    enabled ? path + (before ? "?before=" + before : "") : null,
    schema,
    false,
    null,
    { version: generation },
  );
  const usage = useRead(enabled ? path + "/usage" : null, cacheUsage, false, before ?? null, {
    version: generation,
  });
  const [outcome, setOutcome] = useState<Outcome>();
  const locked = outcome?.phase === "pending" || outcome?.phase === "uncertain";
  const pending = useRef<Attempt | null>(null);
  useEffect(
    () => () => {
      pending.current = null;
    },
    [],
  );
  async function send(target: CacheEntry, requestId?: string) {
    if (!admin || pending.current || target.protected) return;
    if (!requestId && !crypto.randomUUID) {
      setOutcome({
        phase: "failed",
        id: target.id,
        message: "Open this site over HTTPS or on loopback before deleting caches.",
      });
      return;
    }
    const attempt = { target, requestId: requestId ?? crypto.randomUUID() };
    pending.current = attempt;
    setOutcome({ phase: "pending", attempt });
    try {
      await request(path + "/" + target.id + "/delete", deletionReceipt(target.id), {
        csrf,
        post: { request_id: attempt.requestId },
      });
      if (pending.current !== attempt) return;
      setOutcome({ phase: "done", id: target.id });
      checkPermissions?.();
    } catch (error) {
      if (pending.current !== attempt) return;
      if (!(error instanceof Failure)) throw error;
      const message = explain(error);
      if (keepsAttempt(error, !!requestId)) setOutcome({ phase: "uncertain", attempt, message });
      else {
        setOutcome({ phase: "failed", id: target.id, message });
        if (error.code === "actions_cache_in_use" || error.status === 404) checkPermissions?.();
      }
      fail(error);
    } finally {
      if (pending.current === attempt) pending.current = null;
    }
  }
  return (
    <div className="automation action-policies action-caches stack">
      <LeaveGuard
        active={locked}
        within={path}
        message="Leaving discards the deletion request ID. The server may still delete this cache."
      />
      <div className="heading">
        <h1>Actions caches</h1>
        <div className="row">
          <Link to={actions}>Back to Actions</Link>
          <Refresh label="Refresh caches" />
        </div>
      </div>
      {admin && outcome && (
        <Result
          outcome={outcome}
          clear={() => setOutcome(undefined)}
          retry={(attempt) => void send(attempt.target, attempt.requestId)}
        />
      )}
      {!checking &&
        (before === undefined ? (
          <p role="alert">
            Invalid cache page. <Link to={path}>Newest</Link>
          </p>
        ) : (
          <>
            {usage.data ? <Usage data={usage.data} /> : <ReadStatus error={usage.error} usage />}
            {page.data ? (
              <Entries
                items={page.data.items}
                admin={admin}
                locked={locked}
                submit={(target) => void send(target)}
              />
            ) : (
              <ReadStatus error={page.error} />
            )}
            <Pages path={path} before={before} next={page.data?.next} label="Cache pages" />
          </>
        ))}
    </div>
  );
}

function ReadStatus({ error, usage }: { error?: Failure; usage?: boolean }) {
  const label = usage ? "cache usage" : "cache entries";
  if (!error) return <Loading>Loading {label}</Loading>;
  return (
    <p className="problem" role="alert">
      {error.status === 404
        ? usage
          ? "Cache usage is unavailable on this server."
          : "Cache entries are unavailable on this server."
        : "Could not load " + label + ". Refresh caches to try again."}
    </p>
  );
}

function entries(count: number) {
  return count + (count === 1 ? " entry" : " entries");
}

function bytes(size: number) {
  return size.toLocaleString() + (size === 1 ? " byte" : " bytes");
}

function Usage({ data: u }: { data: CacheUsage }) {
  return (
    <section className="panel pad stack" aria-label="Cache usage">
      <h2>Repository usage across all pages</h2>
      <div className="policy-columns">
        <dl className="facts">
          <dt>Stored</dt>
          <dd>
            {entries(u.stored_count)} · {bytes(u.stored_bytes)}
          </dd>
          <dt>Reserved for uploads</dt>
          <dd>
            {entries(u.reserved_count)} · {bytes(u.reserved_bytes)}
          </dd>
          <dt>Total held</dt>
          <dd>
            {u.stored_count + u.reserved_count} of {u.repository_limit_entries} entries ·{" "}
            {(u.stored_bytes + u.reserved_bytes).toLocaleString()} of{" "}
            {bytes(u.repository_limit_bytes)}
          </dd>
        </dl>
        <dl className="facts">
          <dt>Per file</dt>
          <dd>{bytes(u.entry_limit_bytes)}</dd>
          <dt>Installation budget</dt>
          <dd>{bytes(u.installation_limit_bytes)}</dd>
        </dl>
      </div>
    </section>
  );
}

function CacheText({ value }: { value: string }) {
  const escaped = visible(value.replaceAll("\\", "\\\\").replaceAll('"', '\\"'));
  return <code className="cache-text">"{escaped}"</code>;
}

function Facts({ item }: { item: CacheEntry }) {
  return (
    <dl className="facts">
      <dt>Key</dt>
      <dd>
        <CacheText value={item.key} />
      </dd>
      <dt>Scope</dt>
      <dd>
        <CacheText value={item.scope} />
      </dd>
      <dt>Version</dt>
      <dd>
        <code>{item.version}</code>
      </dd>
      <dt>Size</dt>
      <dd>{bytes(item.size)}</dd>
    </dl>
  );
}

function Entries({
  items,
  admin,
  locked,
  submit,
}: {
  items: CacheEntry[];
  admin: boolean;
  locked: boolean;
  submit: (item: CacheEntry) => void;
}) {
  const [review, setReview] = useState<CacheEntry>();
  const opener = useRef<HTMLButtonElement | null>(null);
  function cancel() {
    setReview(undefined);
    opener.current?.focus();
  }
  if (!items.length) return <p className="notice">No caches on this page.</p>;
  return (
    <section className="panel pad" aria-label="Cache entries">
      <ul className="policy-list">
        {items.map((item) => (
          <li className="stack" key={item.id}>
            <div className="row">
              <h2>Cache #{item.id}</h2>
              {admin && !item.protected && (
                <button
                  className="push"
                  type="button"
                  aria-label={"Delete cache #" + item.id}
                  disabled={locked}
                  onClick={(event) => {
                    opener.current = event.currentTarget;
                    setReview(item);
                  }}
                >
                  Delete cache
                </button>
              )}
            </div>
            {review === item ? (
              <section
                className="approval-confirm stack"
                aria-labelledby="cache-confirm"
                onKeyDown={(e) => {
                  if (e.key === "Escape") cancel();
                }}
              >
                <h3 id="cache-confirm">Delete cache #{item.id}?</h3>
                <Facts item={item} />
                <p>Later jobs may have to rebuild these dependencies.</p>
                <div className="row">
                  <button type="button" autoFocus onClick={cancel}>
                    Cancel
                  </button>
                  <button
                    type="button"
                    className="danger"
                    onClick={() => {
                      setReview(undefined);
                      submit(item);
                    }}
                  >
                    Confirm deletion
                  </button>
                </div>
              </section>
            ) : (
              <div className="policy-columns">
                <Facts item={item} />
                <dl className="facts">
                  <dt>Finalized</dt>
                  <dd>
                    <Timestamp date={item.finalized_at} />
                  </dd>
                  <dt>Last used</dt>
                  <dd>
                    <Timestamp date={item.used_at} />
                  </dd>
                  <dt>{item.expired ? "Expired after inactivity" : "Idle expiry"}</dt>
                  <dd>
                    <Timestamp date={item.expires_at} />
                    {item.expired && " · awaiting collection"}
                  </dd>
                  <dt>{item.protected ? "Protected until" : "Protection ended"}</dt>
                  <dd>
                    <Timestamp date={item.protected_until} />
                    {item.protected && " · Refresh caches to check again."}
                  </dd>
                </dl>
              </div>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}

function explain(error: Failure) {
  if (error.uncertain) return "The server did not confirm whether it deleted the entry.";
  if (error.code === "actions_cache_in_use")
    return "This cache is in use. Refresh caches to check protection again.";
  if (error.code === "csrf_failed")
    return "The session check failed. Check your session before trying again.";
  if (error.status === 429) return "Too many requests. Wait before trying again.";
  if (error.code === "recovery_required")
    return "The server is settling an earlier change. Try again later.";
  if (error.code === "request_id_conflict")
    return "This request ID was already used. Check the original result.";
  if (error.status === 404)
    return "The cache may have been removed or this server may not support deletion.";
  return "The server refused deletion. Refresh caches and check your access.";
}

function Result({
  outcome,
  clear,
  retry,
}: {
  outcome: Outcome;
  clear: () => void;
  retry: (attempt: Attempt) => void;
}) {
  const panel = useRef<HTMLElement>(null);
  useEffect(() => {
    if (document.activeElement === document.body) panel.current?.focus();
  }, [outcome.phase]);
  return (
    <section
      ref={panel}
      tabIndex={-1}
      className={"approval-status stack approval-phase-" + outcome.phase}
    >
      {outcome.phase === "pending" ? (
        <Loading>Deleting cache #{outcome.attempt.target.id}</Loading>
      ) : outcome.phase === "uncertain" ? (
        <>
          <h2>Deletion of cache #{outcome.attempt.target.id} unconfirmed</h2>
          <p role="alert">{outcome.message}</p>
          <Facts item={outcome.attempt.target} />
          <p>
            Retry uses the original cache ID and request ID, even if another cache has the same key.
            If the first request failed, retry can delete the original entry.
          </p>
          <CopyValue label="deletion request ID" value={outcome.attempt.requestId} />
          <div className="row">
            <button type="button" onClick={() => retry(outcome.attempt)}>
              Retry original request
            </button>
          </div>
        </>
      ) : (
        <>
          {outcome.phase === "done" ? (
            <p role="status">The server recorded deletion of cache #{outcome.id}.</p>
          ) : (
            <p role="alert">
              Cache #{outcome.id}. {outcome.message}
            </p>
          )}
          <div className="row">
            <button type="button" onClick={clear}>
              Dismiss
            </button>
          </div>
        </>
      )}
    </section>
  );
}
