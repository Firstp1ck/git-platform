import { useContext, useEffect, useState } from "react";
import { Access, ack, useRead, useWrite } from "./api";
import {
  advicePolicy,
  methods,
  providers,
  routeLabel,
  routes,
  useDisabledRoute,
  type Route,
} from "./advice";
import { unsupported } from "./automation";
import { Loading, Problem, WriteProblem } from "./ui";

export function AdviceSettings({ path, dirty }: { path: string; dirty: (value: boolean) => void }) {
  const { generation, checking } = useContext(Access);
  const { data, error, refreshing, retry } = useRead(path, advicePolicy, true, null, {
    version: generation,
  });
  const disabled = useDisabledRoute(error, !!data && !refreshing, retry);
  const save = useWrite(path, ack, true);
  const [draft, edit] = useState<Route[]>();
  const [confirmed, confirm] = useState(false);
  const [message, notify] = useState("");
  const selected = draft ?? data?.enabled ?? [];
  const changed = !!data && selected.join(",") !== data.enabled.join(",");
  const obsolete = selected.some((value) => !data?.available.includes(value));
  const paused = checking || refreshing || !!error || !data;
  const edited = changed || save.locked;
  useEffect(() => {
    dirty(edited);
    return () => dirty(false);
  }, [dirty, edited]);
  useEffect(() => {
    if (paused) confirm(false);
  }, [paused]);

  function change(next?: Route[]) {
    edit(next?.join(",") === data?.enabled.join(",") ? undefined : next);
    confirm(false);
    notify("");
    save.clearError();
  }
  function submit() {
    const payload =
      save.attempt?.payload ??
      (data && !paused && confirmed && changed && !obsolete
        ? { version: String(data.version), routes: selected.join(",") }
        : undefined);
    if (!payload) return;
    notify("");
    save.send(
      payload,
      () => {
        change();
        notify("Review routes acknowledged. Check the saved choices below.");
        retry();
      },
      (problem) => {
        if (problem.code === "policy_changed" || problem.code === "advice_disabled") {
          confirm(false);
          notify(
            "Review routes changed. Compare your edits with the latest saved choices and confirm again.",
          );
          retry();
        }
      },
    );
  }
  return (
    <section className="panel pad stack advice-settings" aria-label="Review agents">
      <h2>Review agents</h2>
      {message && <span role="status">{message}</span>}
      {unsupported(error) ? (
        <span>Review agents are unavailable on this server.</span>
      ) : error ? (
        <Problem error={error} retry={retry}>
          {disabled && "Review routes are unavailable. Check with the operator."}
        </Problem>
      ) : (
        !data && <Loading>Loading review routes</Loading>
      )}
      {data && (
        <>
          <p>
            Direct API calls use the reviewer’s own key and may incur charges, even on failure. For
            signed-in tools, reviewers paste the prompt themselves. Their provider account
            determines access and billing.
          </p>
          <div className="notice">
            <strong>Saved routes · Version {data.version}</strong>
            {data.enabled.length ? (
              data.enabled.map((value) => (
                <div key={value}>
                  {routeLabel(value)}
                  {!data.available.includes(value) && " · Unavailable"}
                </div>
              ))
            ) : (
              <div>None enabled</div>
            )}
          </div>
          {!data.available.length && <span>The operator has made no routes available.</span>}
          <fieldset className="stack" disabled={paused || save.locked}>
            {providers.map((provider) => (
              <fieldset className="event-options" key={provider}>
                <legend>{provider}</legend>
                {routes
                  .filter((value) => methods[value].provider === provider)
                  .map((value) => {
                    const available = data.available.includes(value);
                    const checked = selected.includes(value);
                    return (
                      <label className="row check" key={value}>
                        <input
                          type="checkbox"
                          aria-label={routeLabel(value)}
                          aria-describedby={"route-" + value}
                          checked={checked}
                          disabled={!available && !checked}
                          onChange={(e) =>
                            change(
                              e.target.checked
                                ? [...selected, value].sort()
                                : selected.filter((v) => v !== value),
                            )
                          }
                        />
                        <span>
                          {methods[value].tool ?? "Direct API"}
                          <br />
                          <span id={"route-" + value} className="subtle">
                            {available ? "Allowed by operator" : "Unavailable"}
                          </span>
                        </span>
                      </label>
                    );
                  })}
              </fieldset>
            ))}
            {obsolete ? (
              <span role="alert">
                Uncheck unavailable routes before saving. Earlier advice stays visible to members.
              </span>
            ) : (
              changed && (
                <label className="row check">
                  <input
                    type="checkbox"
                    checked={confirmed}
                    onChange={(e) => confirm(e.target.checked)}
                  />
                  {selected.length
                    ? "Confirm review routes for this repository"
                    : "Confirm disabling all review routes"}
                </label>
              )
            )}
          </fieldset>
        </>
      )}
      <WriteProblem {...save} />
      {save.attempt && (
        <span>
          Retry version {save.attempt.payload.version} ·{" "}
          {save.attempt.payload.routes || "Disable all routes"}
        </span>
      )}
      {(data || save.attempt) && (
        <div className="row">
          <button
            className="primary"
            disabled={
              checking ||
              save.pending ||
              (!save.attempt && (paused || !changed || obsolete || !confirmed))
            }
            onClick={submit}
          >
            {save.pending
              ? "Saving routes…"
              : save.attempt
                ? "Retry review routes"
                : "Save review routes"}
          </button>
          {draft && (
            <button disabled={save.locked} onClick={() => change()}>
              Discard edits
            </button>
          )}
        </div>
      )}
    </section>
  );
}
