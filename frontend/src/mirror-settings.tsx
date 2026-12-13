import { useContext, useEffect, useRef, useState } from "react";
import { Access, ack, type Failure, useRead, useWrite } from "./api";
import { unsupported, visible } from "./automation";
import { receipt } from "./distribution";
import { History, NewMirror, Preview, ScopeSummary } from "./mirror-setup";
import { mirrors, reconnect, type Mirror, type Mirrors } from "./mirrors";
import { LeaveGuard, Loading, Problem, Timestamp, useConfirmation } from "./ui";
import "./mirrors.css";

const states = {
  preview_queued: "Preview queued",
  checking: "Checking both copies",
  review: "Ready for review",
  sync_queued: "Sync queued",
  syncing: "Sync in progress",
  active: "Active",
  paused: "Paused",
};
const results = {
  none: "",
  preview: "Preview ready. Check the proposed changes before approving.",
  synced: "Sync completed.",
  unchanged: "The selected branches and tags matched. No changes needed.",
  verified:
    "The destination matched the planned update after an interruption. Delivery was not acknowledged. Review before resuming.",
  conflict: "The copies diverged. Inspect and align both copies manually, then preview again.",
  protected:
    "A branch or remote policy blocked the update. Check protections and default branches before previewing again.",
  not_empty: "Exact requires an empty destination. Create a new one and set up a separate mirror.",
  missing_source:
    "A selected branch is missing. Check the source or recreate the mirror with different branches.",
  unavailable: "Check the connection and repository mode. Reconnect after credential changes.",
  remote_error:
    "Check remote access, permissions and atomic update support. Reconnect if credentials changed.",
  limit:
    "A transfer limit was reached. Check repository size and narrow the selection in a new mirror.",
  interrupted: "The worker stopped. Inspect both copies and preview again.",
  uncertain:
    "The destination may have changed. Inspect both copies and ask the operator to check recovery before previewing again.",
  restored: "Approval was cleared after a restore. Check both copies before previewing again.",
};
type Fields = Record<string, string>;
type Action = "approve" | "preview" | "sync" | "pause" | "remove" | "reconnect";
type Control = (action: Action, fields?: Fields) => void;

function Approval({ data, item, send }: { data: Mirrors; item: Mirror; send: Control }) {
  const [history, share] = useState(false);
  const [destructive, allow] = useState(false);
  const exact = item.policy === "exact";
  return (
    <div className="stack mirror-review">
      <History data={data} scope={item} />
      <label className="check">
        <input type="checkbox" checked={history} onChange={(e) => share(e.target.checked)} />I
        approve transferring this history and future updates within this selection, including any
        automatic transfers on a schedule or after a push.
      </label>
      {exact && (
        <label className="check">
          <input type="checkbox" checked={destructive} onChange={(e) => allow(e.target.checked)} />I
          allow Exact rewrites and deletions.{" "}
          {item.direction === "push"
            ? "The remote protects its current default branch against deletion, even if the default changes."
            : "The source account can see every branch and tag. Hidden refs may be treated as deletions."}
        </label>
      )}
      <button
        className={exact ? "danger" : "primary"}
        disabled={!history || (exact && !destructive)}
        onClick={() => send("approve", { digest: item.digest!, confirm: exact ? "exact" : "sync" })}
      >
        Approve and sync
      </button>
    </div>
  );
}

function MirrorCard({ data, item, send }: { data: Mirrors; item: Mirror; send: Control }) {
  const { choice, open, cancel, dismiss } = useConfirmation<"remove" | "reconnect" | "preview">();
  const paused = item.state === "paused";
  const busy = item.state === "checking" || item.state === "syncing";
  const queued = item.state === "preview_queued" || item.state === "sync_queued";
  const review = item.state === "review";
  const connection = reconnect(data, item);
  const usable = item.available && !!connection;
  return (
    <article className="panel pad stack" aria-label={"Mirror #" + item.id}>
      <div className="row">
        <h2>
          {item.direction === "push" ? "Push" : "Pull"} mirror #{item.id}
        </h2>
        <span className="subtle">
          {item.remote ? "Operator · " + item.remote : "Owner connection"}
        </span>
        <strong className="push mirror-state">{states[item.state]}</strong>
      </div>
      <ScopeSummary data={data} scope={item} />
      <div>
        <div className="row subtle">
          <span>
            Last check {item.checked_at ? <Timestamp date={item.checked_at} /> : "pending"}
          </span>
          {item.next_at && (
            <span>
              Next scheduled check <Timestamp date={item.next_at} />
            </span>
          )}
        </div>
        {item.result !== "preview" || review ? results[item.result] : "Last check was a preview."}
      </div>
      {(review || item.total > 0) && (
        <div>
          <strong>
            {review ? "Proposed changes" : "Last check changes"} · {item.total}
          </strong>
          {item.total > item.changes.length && (
            <>
              {" "}
              (showing {item.changes.length} of {item.total})
            </>
          )}
          {item.changes.map((change) => (
            <div className="mirror-change" key={change.ref}>
              <span>
                {change.action} <code>{visible(change.ref)}</code>
              </span>
              <code>
                {change.before ?? "absent"} → {change.after ?? "absent"}
              </code>
            </div>
          ))}
        </div>
      )}
      {!usable && (
        <div className="problem">
          Connection unavailable.{" "}
          {connection
            ? "Reconnect after credential changes."
            : "Check the original URL and connection with the operator."}{" "}
          For a different endpoint, mode or visibility, remove and recreate the mirror.
        </div>
      )}
      {queued && <span>Waiting for the next worker run. Refresh to check progress.</span>}
      {(queued || item.state === "active") && (
        <span className="subtle">
          Pausing stops future runs and clears approval. A transfer already in progress may finish.
        </span>
      )}
      {paused && (
        <span>
          To resume, request a fresh preview and approve it. To change the selection, remove this
          mirror and create another.
        </span>
      )}
      {busy ? (
        <div className="notice">
          Controls are locked until the worker finishes. If progress stops, ask the operator to run
          recovery.
        </div>
      ) : (
        <>
          {review && usable && !choice && <Approval data={data} item={item} send={send} />}
          <div className="row" hidden={!!choice}>
            {item.state === "active" && usable && (
              <button className="primary" onClick={() => send("sync")}>
                Sync now
              </button>
            )}
            {(review || paused) && usable && (
              <button onClick={(e) => open("preview", e.currentTarget)}>Preview again</button>
            )}
            {paused && connection && (
              <button onClick={(e) => open("reconnect", e.currentTarget)}>Reconnect</button>
            )}
            {!paused && <button onClick={() => send("pause")}>Pause</button>}
            <button className="danger push" onClick={(e) => open("remove", e.currentTarget)}>
              Remove
            </button>
          </div>
          {choice && (
            <div
              className="notice stack"
              onKeyDown={(e) => {
                if (e.key === "Escape") dismiss();
              }}
            >
              <div className="row">
                <button ref={cancel} onClick={dismiss}>
                  Cancel
                </button>
                {choice === "remove" && (
                  <>
                    Remove mirror #{item.id}? Both copies stay intact. This ends future transfers
                    and removes access to saved credentials.
                    <button className="danger" onClick={() => send("remove")}>
                      Confirm removal
                    </button>
                  </>
                )}
              </div>
              {choice !== "remove" && connection && (
                <>
                  <History data={data} scope={item} />
                  {choice === "reconnect" && (
                    <span>
                      Reconnect to <code>{connection.url}</code> with{" "}
                      {item.remote
                        ? "the current operator revision"
                        : "new credentials or anonymous access"}
                      . This replaces the old connection and requires fresh approval.
                    </span>
                  )}
                  <Preview
                    custom={choice === "reconnect" && !item.remote}
                    revision={choice === "reconnect" ? connection.revision : undefined}
                    label={choice === "preview" ? "Queue preview" : "Reconnect and preview"}
                    submit={(credentials) =>
                      choice === "preview"
                        ? send("preview")
                        : send("reconnect", {
                            ...credentials,
                            url: connection.url,
                            revision: connection.revision,
                            confirm: "preview",
                          })
                    }
                  />
                </>
              )}
            </div>
          )}
        </>
      )}
    </article>
  );
}

export function MirrorSettings({ root }: { root: string }) {
  const path = root + "/mirrors";
  const { checking, generation } = useContext(Access);
  // Issue UUIDs here so useWrite never retains credentials in a replayable attempt.
  const add = useWrite(path, receipt);
  const control = useWrite("", ack);
  const [creating, edit] = useState(false);
  const [message, notify] = useState("");
  const trigger = useRef<HTMLButtonElement>(null);
  const feedback = useRef<HTMLDivElement>(null);
  const pending = add.pending || control.pending;
  const error = add.error ?? control.error;
  const denied =
    error?.status === 403 || error?.status === 401 || error?.code === "repository_not_found";
  const list = useRead(denied ? null : path, mirrors, true, null, { version: generation });
  const data = unsupported(list.error) ? undefined : list.data;
  const locked = pending || checking || list.refreshing || !!list.error || error?.uncertain;
  const full = data && (data.items.length >= 8 || data.items.some((m) => m.direction === "pull"));
  const available =
    data && (data.custom || (data.configuration === "ready" && data.remotes.length > 0));
  const secure = !!crypto.randomUUID;
  // Keep the editor draft across refreshes, but discard confirmations and credentials.
  const epoch = [
    generation,
    list.generation,
    pending,
    checking,
    data?.mode_version,
    data?.visibility_version,
    data?.repository,
  ].join("-");
  useEffect(() => {
    if (!data) edit(false);
    if (!checking && (error || message || list.error)) feedback.current?.focus();
  }, [data, checking, error, message, list.error]);
  function clear() {
    notify("");
    add.clearError();
    control.clearError();
  }
  function refresh() {
    clear();
    list.retry();
  }
  function rejected(problem: Failure) {
    if (problem.status === 409 || problem.code === "not_found") list.retry();
  }
  function send(item: Mirror, action: Action, extra: Fields = {}) {
    if (locked || !secure) return;
    clear();
    control.send(
      { ...extra, version: String(item.version), request_id: crypto.randomUUID() },
      () => {
        notify("Request accepted for mirror #" + item.id + ". Check the updated list below.");
        list.retry();
      },
      rejected,
      path + "/" + item.id + "/" + action,
    );
  }
  function create(fields: Fields) {
    if (locked || !secure || full) return;
    clear();
    add.send(
      { ...fields, request_id: crypto.randomUUID() },
      ({ id }) => {
        edit(false);
        notify("Preview requested for mirror #" + id + ".");
        list.retry();
      },
      rejected,
    );
  }
  return (
    <div className="mirrors stack">
      <LeaveGuard active={creating || pending} />
      <div className="row">
        <h1>Mirrors</h1>
        <button
          className="push"
          disabled={pending || checking || list.refreshing}
          onClick={refresh}
        >
          Refresh mirrors
        </button>
        {data && !creating && !full && available && (
          <button
            ref={trigger}
            className="primary"
            disabled={locked || !secure}
            onClick={() => {
              clear();
              edit(true);
            }}
          >
            Add mirror
          </button>
        )}
      </div>
      <div
        ref={feedback}
        tabIndex={-1}
        hidden={
          !!data && !error && !message && !list.error && !pending && secure && !list.refreshing
        }
      >
        {list.error && (
          <Problem error={list.error}>
            {unsupported(list.error) &&
              "Mirrors are unavailable on this host. Other settings remain available."}
          </Problem>
        )}
        {!data && !list.error && !denied && <Loading>Loading mirrors</Loading>}
        {list.refreshing && <Loading>Refreshing mirrors</Loading>}
        {pending && <Loading>Submitting mirror request</Loading>}
        {error && (
          <Problem error={error}>
            {error.uncertain &&
              "The result is uncertain. Refresh mirrors and inspect both copies before trying again."}
          </Problem>
        )}
        {message && (
          <div className="notice" role="status">
            {message}
          </div>
        )}
        {!secure && <span role="alert">Use HTTPS or loopback to make changes.</span>}
      </div>
      {data && (
        <fieldset className="stack" disabled={locked || !secure}>
          {data.mode === "hybrid" && (
            <div className="notice">
              Hybrid only supports push mirrors from the public store. All branches include
              published review branches before merge. Private spaces stay separate.
            </div>
          )}
          {data.configuration !== "ready" && (
            <span>
              {data.configuration === "invalid"
                ? "Operator configuration is invalid."
                : "No operator remotes configured."}{" "}
              Ask the operator to check the configuration.
              {data.custom && " Owner connections are available."}
            </span>
          )}
          {!data.items.length && !creating && (
            <div className="panel pad stack">
              <h2>No mirrors yet</h2>
              <span>
                {data.mode === "hybrid"
                  ? "Push public history to another server."
                  : "Pull history from one source or push to up to eight destinations."}{" "}
                Preview the changes before allowing any transfer.
              </span>
              {!available && (
                <span>Ask the operator to enable a connection for this repository.</span>
              )}
            </div>
          )}
          {full && (
            <span>
              This repository has reached its mirror limit. Paused mirrors count toward the limit.
            </span>
          )}
          {creating && (
            <NewMirror
              full={!!full}
              data={data}
              epoch={epoch}
              create={create}
              cancel={() => {
                edit(false);
                requestAnimationFrame(() => trigger.current?.focus());
              }}
            />
          )}
          {data.items.map((item) => (
            <MirrorCard
              key={epoch + ":" + item.id + ":" + item.version}
              data={data}
              item={item}
              send={(action, fields) => send(item, action, fields)}
            />
          ))}
        </fieldset>
      )}
    </div>
  );
}
