import { useContext, useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router";
import { Access, ack, type Failure, useRead, useWrite } from "./api";
import { AdviceSettings } from "./advice-settings";
import { unsupported } from "./automation";
import { Deliveries } from "./deliveries";
import { receipt } from "./distribution";
import { cursor } from "./routes";
import { events, hooks, modes, policy, type Hooks } from "./integrations";
import { LeaveGuard, Loading, Problem, Timestamp, useConfirmation, WriteProblem } from "./ui";

export function IntegrationSettings({ root }: { root: string }) {
  const { automationDenied, checking, checkPermissions, generation } = useContext(Access);
  const [query] = useSearchParams();
  const [editing, setEditing] = useState(false);
  const [changing, setChanging] = useState(false);
  const [editingAdvice, setEditingAdvice] = useState(false);
  const [retrying, setRetrying] = useState(false);
  const path = root + "/integrations";
  const list = useRead(automationDenied ? null : path + "/hooks", hooks, true, null, {
    version: generation,
  });
  if (automationDenied)
    return <p role="alert">Access to integrations was denied. Refresh access to try again.</p>;
  const unavailable = unsupported(list.error);
  return (
    <div
      className={"automation integrations stack" + (cursor(query, "delivery") ? " selected" : "")}
    >
      <LeaveGuard
        active={editing || changing || editingAdvice || retrying}
        within={(path, search) =>
          !retrying &&
          path === root + "/settings" &&
          new URLSearchParams(search).get("tab") === "integrations"
        }
        message="Leaving discards unsaved changes and request IDs. A pending request may still finish."
      />
      <div className="row">
        <h1>Integrations</h1>
        <Link className="push" to={root + "/contributions"}>
          Declared contributions
        </Link>
        <button disabled={checking} onClick={checkPermissions}>
          Refresh integrations
        </button>
      </div>
      {list.error && (
        <Problem error={list.error} retry={list.retry}>
          {unavailable &&
            "Integrations are unavailable on this server. General settings remain available."}
        </Problem>
      )}
      {!list.data && !list.error && <Loading>Loading subscriptions</Loading>}
      {(!unavailable || list.data) && (
        <div className="security">
          <div className="stack configuration">
            {list.data && (
              <Subscriptions
                path={path + "/hooks"}
                data={list.data}
                paused={!!list.error || list.refreshing || !!checking}
                refresh={list.retry}
                dirty={setEditing}
              />
            )}
            <ContributionPolicy path={path + "/contribution-policy"} dirty={setChanging} />
            <AdviceSettings path={root + "/advice-policy"} dirty={setEditingAdvice} />
          </div>
          <Deliveries
            path={path + "/deliveries"}
            subscriptions={list.error || list.refreshing ? undefined : list.data}
            dirty={setRetrying}
          />
        </div>
      )}
    </div>
  );
}

type EditorProps = { path: string; dirty: (value: boolean) => void };

function Subscriptions({
  path,
  data,
  paused,
  refresh,
  dirty,
}: EditorProps & { data: Hooks; paused: boolean; refresh: () => void }) {
  const subscribe = useWrite(path, receipt, true);
  const remove = useWrite("", ack, true);
  const [name, select] = useState("");
  const [chosen, choose] = useState<string[]>([]);
  const [confirmed, confirm] = useState("");
  const removal = useConfirmation<number>();
  const removing = removal.choice;
  const [message, notify] = useState("");
  const locked = subscribe.locked || remove.locked;
  const edited = locked || !!name || !!chosen.length || !!removing;
  useEffect(() => {
    dirty(edited);
    return () => dirty(false);
  }, [dirty, edited]);
  useEffect(() => {
    if (removing && !remove.locked && !data.items.some((item) => item.id === removing))
      removal.dismiss();
  }, [removing, remove.locked, data.items, removal.dismiss]);
  const available =
    data.configuration === "ready"
      ? data.destinations.filter((d) => !data.items.some((s) => s.name === d.name))
      : [];
  const target = available.find((d) => d.name === name);
  const fields =
    target && chosen.length
      ? {
          ...target,
          generation: String(target.generation),
          events: chosen.join(","),
          visibility: data.visibility,
          visibility_version: String(data.visibility_version),
        }
      : undefined;
  const preview = fields ? JSON.stringify(fields) : "";
  function reset() {
    select("");
    choose([]);
    confirm("");
    subscribe.clearError();
  }
  function refused(error: Failure) {
    if (
      ["visibility_changed", "destination_changed", "subscription_exists", "not_found"].includes(
        error.code,
      )
    ) {
      confirm("");
      removal.dismiss();
      refresh();
    }
  }
  function add() {
    const payload = subscribe.attempt?.payload ?? (confirmed === preview ? fields : undefined);
    if (!payload || (paused && !subscribe.attempt)) return;
    notify("");
    subscribe.send(
      payload,
      ({ id }) => {
        reset();
        notify("Subscription #" + id + " acknowledged. Check its current status below.");
        refresh();
      },
      refused,
    );
  }
  function discard() {
    const id = removing;
    if (!id) return;
    notify("");
    remove.send(
      remove.attempt?.payload ?? {},
      () => {
        removal.dismiss();
        notify("Removed subscription #" + id + ". Delivery history remains available.");
        refresh();
      },
      refused,
      path + "/" + id + "/remove",
    );
  }
  return (
    <section className="panel stack pad">
      <h2>Event subscriptions</h2>
      {message && <span role="status">{message}</span>}
      {data.configuration !== "ready" ? (
        <span className="notice">
          {data.configuration === "invalid"
            ? "Destination configuration is invalid."
            : "No destinations are configured."}{" "}
          Delivery is paused. Ask the operator to check the configuration.
        </span>
      ) : (
        !available.length && <span>No more destinations available.</span>
      )}
      {data.items.map((item) => (
        <article className="record stack" key={item.id}>
          <div className="row">
            <strong>
              #{item.id} · {item.name}
            </strong>
            <span className="push">{item.active ? "Active" : "Inactive"}</span>
          </div>
          <div>
            {item.origin} · Generation {item.generation} · {item.visibility}
            <br />
            <code>{item.events.join(", ")}</code>
          </div>
          {item.missed > 0 && (
            <div className="problem" role="alert">
              {item.missed} missed events. Last missed{" "}
              {item.last_missed_at && <Timestamp date={item.last_missed_at} />}. The receiver may
              need to reconcile its state.
            </div>
          )}
          <div className="row">
            <Link to={"?tab=integrations&hook=" + item.id}>Delivery history for #{item.id}</Link>
            <button
              hidden={removing === item.id}
              className="danger push"
              disabled={locked || paused}
              aria-label={"Remove " + item.name}
              onClick={(e) => {
                removal.open(item.id, e.currentTarget);
                remove.clearError();
                notify("");
              }}
            >
              Remove
            </button>
            {removing === item.id && (
              <div
                className="notice stack"
                onKeyDown={(e) => {
                  if (!locked && e.key === "Escape") removal.dismiss();
                }}
              >
                Remove {item.name}? Waiting deliveries stop. A transmission already in progress may
                still arrive.
                <div className="row">
                  <button ref={removal.cancel} disabled={locked} onClick={removal.dismiss}>
                    Cancel
                  </button>
                  <button disabled={locked || paused} className="danger" onClick={discard}>
                    Confirm removal
                  </button>
                </div>
              </div>
            )}
          </div>
        </article>
      ))}
      {remove.pending && <Loading>Removing subscription</Loading>}
      <WriteProblem {...remove} />
      {remove.attempt && <button onClick={discard}>Retry removal of #{removing}</button>}
      {!data.items.length && <span>No subscriptions yet.</span>}
      {(available.length > 0 || name || chosen.length > 0) && !subscribe.locked && (
        <fieldset
          className="record stack"
          disabled={locked || paused}
          onChange={() => {
            confirm("");
            subscribe.clearError();
            notify("");
          }}
        >
          <label>
            Destination
            <select value={name} onChange={(e) => select(e.target.value)}>
              <option value="">Choose an approved service</option>
              {name && !target && (
                <option disabled value={name}>
                  {name} (unavailable)
                </option>
              )}
              {available.map((d) => (
                <option key={d.name} value={d.name}>
                  {d.name} · {d.origin}
                </option>
              ))}
            </select>
          </label>
          <fieldset className="event-options">
            <legend>Events to send</legend>
            {events.map((event) => (
              <label key={event} className="check row">
                <input
                  type="checkbox"
                  checked={chosen.includes(event)}
                  onChange={(e) =>
                    choose(
                      e.target.checked
                        ? [...chosen, event].sort()
                        : chosen.filter((v) => v !== event),
                    )
                  }
                />
                <code>{event}</code>
              </label>
            ))}
          </fieldset>
        </fieldset>
      )}
      {fields && !subscribe.locked && (
        <div className="notice stack">
          <strong>
            {fields.name} · Generation {fields.generation} · {fields.origin}
          </strong>
          <span>
            Send {chosen.join(", ")} from this {fields.visibility} repository. Each event includes
            the delivery ID, event type, time, repository ID, subject ID and commit ID when
            applicable.
          </span>
          <span>
            Names, messages, files, logs, account data and links stay private. Signing out won’t
            stop delivery.
          </span>
          <label className="row check">
            <input
              type="checkbox"
              checked={confirmed === preview}
              disabled={locked || paused}
              onChange={(e) => confirm(e.target.checked ? preview : "")}
            />
            Confirm {fields.visibility} event sharing
          </label>
        </div>
      )}
      <WriteProblem {...subscribe} />
      {subscribe.attempt && (
        <span>
          {subscribe.attempt.payload.origin} · {subscribe.attempt.payload.visibility} ·{" "}
          {subscribe.attempt.payload.events}
        </span>
      )}
      {(available.length > 0 || name || chosen.length > 0 || subscribe.locked) && (
        <div className="row">
          <button
            className="primary"
            disabled={
              subscribe.pending ||
              remove.locked ||
              (!subscribe.attempt && (paused || !fields || confirmed !== preview))
            }
            onClick={add}
          >
            {subscribe.pending
              ? "Subscribing…"
              : subscribe.attempt
                ? "Retry subscription"
                : "Subscribe"}
          </button>
          {(name || chosen.length > 0) && (
            <button disabled={locked} onClick={reset}>
              Clear selection
            </button>
          )}
        </div>
      )}
    </section>
  );
}

function ContributionPolicy({ path, dirty }: EditorProps) {
  const { generation, checking } = useContext(Access);
  const { data, error, refreshing, retry } = useRead(path, policy, true, null, {
    version: generation,
  });
  const [choice, choose] = useState("");
  const [message, notify] = useState("");
  const save = useWrite(path, ack, true);
  const edited = !!choice || save.locked;
  useEffect(() => {
    dirty(edited);
    return () => dirty(false);
  }, [dirty, edited]);
  function submit() {
    const fields =
      save.attempt?.payload ??
      (data && choice ? { version: String(data.version), mode: choice } : undefined);
    if (!fields) return;
    notify("");
    save.send(
      fields,
      () => {
        choose("");
        notify("Policy change acknowledged. Check the current policy below.");
        retry();
      },
      (e) => {
        if (e.code === "policy_changed") retry();
      },
    );
  }
  return (
    <section className="panel pad stack">
      <h2>Contribution policy</h2>
      {message && <span role="status">{message}</span>}
      {error && <Problem error={error} retry={retry} />}
      {!data && !error && <Loading>Loading policy</Loading>}
      {data && (
        <>
          <span>
            Current policy · {modes[data.mode]} · Version {data.version}
          </span>
          <label>
            Automated contributions
            <select
              disabled={save.locked || !!error || refreshing}
              value={choice || data.mode}
              onChange={(e) => {
                choose(e.target.value === data.mode ? "" : e.target.value);
                save.clearError();
                notify("");
              }}
            >
              {Object.entries(modes).map(([value, label]) => (
                <option key={value} value={value}>
                  {label}
                </option>
              ))}
            </select>
          </label>
          <span className="hint">Changing this policy never publishes pending contributions.</span>
        </>
      )}
      <WriteProblem {...save} />
      <div className="row">
        <button
          className="primary"
          disabled={
            checking ||
            save.pending ||
            (!save.attempt && (!choice || choice === data?.mode || !!error || refreshing || !data))
          }
          onClick={submit}
        >
          {save.pending ? "Saving…" : save.attempt ? "Retry policy change" : "Save policy"}
        </button>
        {choice && (
          <button
            disabled={save.locked}
            onClick={() => {
              choose("");
              save.clearError();
            }}
          >
            Cancel
          </button>
        )}
      </div>
    </section>
  );
}
