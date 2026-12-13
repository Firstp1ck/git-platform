import { useContext, useState } from "react";
import { Access, type Repo, useRead } from "./api";
import {
  advice,
  advicePolicy,
  methods,
  modelName,
  previewCommand,
  routeLabel,
  routes,
  shellOrigin,
  useDisabledRoute,
  type AdvicePolicy,
  type Route,
} from "./advice";
import { unsupported } from "./automation";
import type { ReviewSummary } from "./landing";
import { Inputs } from "./merge-history";
import { CopyValue, Loading, Person, Problem, Timestamp } from "./ui";

type Props = {
  root: string;
  repo: Repo;
  number: number;
  summary: ReviewSummary;
  current: boolean;
};

export function ReviewAgents(props: Props) {
  const [open, expand] = useState(false);
  return (
    <section className="panel pad stack review-agents">
      <div className="row">
        <button aria-expanded={open} onClick={() => expand(!open)}>
          Ask a review agent
        </button>
        <span className="subtle">Members only · Advisory</span>
      </div>
      {open && <AdvicePanel {...props} />}
    </section>
  );
}

function AdvicePanel({ root, repo, number, summary, current }: Props) {
  const { generation, checking } = useContext(Access);
  const [before, setBefore] = useState<number | null>(null);
  const policy = useRead(
    checking ? null : "/repos/" + repo.id + "/advice-policy",
    advicePolicy,
    false,
    null,
    { version: generation },
  );
  const history = useRead(
    policy.data ? root + "/advice" + (before ? "?before=" + before : "") : null,
    advice,
    false,
    null,
    { version: generation },
  );
  const disabled = useDisabledRoute(policy.error ?? history.error, !!history.data, policy.retry);
  if (unsupported(policy.error) || unsupported(history.error))
    return <p>Review agents are unavailable on this server. Human review is still available.</p>;
  if (disabled)
    return (
      <p role="alert">This route is unavailable. Refresh the review to check enabled routes.</p>
    );
  if (policy.error) return <Problem error={policy.error} retry={policy.retry} />;
  if (!policy.data) return <Loading>Loading review routes</Loading>;
  const revision = current && !checking ? summary.revision : null;
  return (
    <>
      {repo.can_collaborate && revision && root === "/repos/" + repo.id + "/pulls/" + number && (
        <PrepareCommand
          policy={policy.data}
          repo={repo.id}
          number={number}
          generation={summary.generation}
          revision={revision}
        />
      )}
      <div className="merge-row stack">
        <strong>Shared advice</strong>
        <span className="hint">
          Members declare the provider and model. Advice never counts as approval or a check.
        </span>
        {history.error ? (
          <Problem error={history.error} retry={history.retry} />
        ) : !history.data ? (
          <Loading>Loading advice</Loading>
        ) : !history.data.items.length ? (
          <p>{before ? "No older advice." : "No advice shared yet."}</p>
        ) : (
          history.data.items.map((item) => {
            const matches =
              revision &&
              item.generation === summary.generation &&
              item.base_oid === revision.base_oid &&
              item.head_oid === revision.head_oid;
            return (
              <article key={item.id} className="merge-row stack">
                <div className="row">
                  <strong>{matches ? "Current comparison" : "Historical"}</strong>
                  Generation {item.generation}
                  <Timestamp date={item.created_at} />
                </div>
                <div>
                  Declared by <Person user={item.author} /> · {routeLabel(item.route)} ·{" "}
                  <code>{item.model}</code>
                </div>
                <Inputs pair={item} source="(head)" target="(base)" />
                <p className="review-body">{item.body}</p>
              </article>
            );
          })
        )}
        <div className="row">
          {before && <button onClick={() => setBefore(null)}>Newest advice</button>}
          {history.data?.next && (
            <button onClick={() => setBefore(history.data!.next)}>Older advice</button>
          )}
        </div>
      </div>
    </>
  );
}

function PrepareCommand({
  policy,
  repo,
  number,
  generation,
  revision,
}: {
  policy: AdvicePolicy;
  repo: number;
  number: number;
  generation: number;
  revision: NonNullable<ReviewSummary["revision"]>;
}) {
  const [route, choose] = useState<Route>();
  const [model, enter] = useState("");
  const [prepared, prepare] = useState<string>();
  const enabled = routes.filter((r) => policy.enabled.includes(r) && policy.available.includes(r));
  if (!enabled.length)
    return (
      <p>
        No review routes enabled. Ask the owner to enable an available route in Integrations or the
        operator to make one available.
      </p>
    );
  const origin = window.location.origin;
  if (!shellOrigin(origin))
    return (
      <p>
        To prepare a command, reopen this page at the host’s canonical http://127.0.0.1 address with
        its port or its trusted HTTPS domain.
      </p>
    );
  const command =
    route && enabled.includes(route)
      ? previewCommand(origin, {
          repo_id: repo,
          number,
          generation,
          ...revision,
          version: policy.version,
          route,
          model,
        })
      : undefined;
  const invalid = !!model && !modelName.test(model);
  const tool = route && methods[route].tool;
  return (
    <div className="stack">
      <fieldset className="event-options">
        <legend>Provider and route</legend>
        {enabled.map((value) => (
          <label key={value} className="row check">
            <input
              type="radio"
              name="review-route"
              value={value}
              checked={route === value}
              onChange={() => {
                choose(value);
                prepare(undefined);
              }}
            />
            <span>{routeLabel(value)}</span>
          </label>
        ))}
      </fieldset>
      {route && (
        <div className="notice" role="status">
          {tool ? (
            <>
              Manual handoff. Paste the prompt into your own signed-in {tool} session in an empty
              workspace with tools and extensions off. Check the model, access and billing on your
              account.
            </>
          ) : (
            <>
              A confirmed run sends the patch to {methods[route].provider} using your local API key.
              Each run may incur a charge, even on failure.{" "}
              {route === "google-api" &&
                "Check your Google tier and region. Unpaid use may allow Google to use your input to improve its products."}
            </>
          )}
        </div>
      )}
      <label>
        Model ID
        <input
          autoCapitalize="none"
          autoComplete="off"
          spellCheck={false}
          value={model}
          aria-invalid={invalid}
          aria-describedby="model-help"
          onChange={(e) => {
            enter(e.target.value);
            prepare(undefined);
          }}
        />
      </label>
      <span id="model-help" className="subtle" role={invalid ? "alert" : undefined}>
        Use 1–100 letters (A–Z, a–z), digits, dots, underscores or hyphens. Start with a letter or
        digit.
      </span>
      <p>
        Preview reads the pinned patch and omissions from this Git host using your CLI account.
        Nothing goes to a provider or gets shared during preview.
      </p>
      <button disabled={!command} onClick={() => prepare(command)}>
        Prepare preview command
      </button>
      {command && prepared === command && (
        <div className="notice stack advice-command">
          <strong role="status">
            Linux shell · Run from your trusted installation directory. Never run the script from
            the checkout under review.
          </strong>
          <CopyValue value={command} label="preview command" />
        </div>
      )}
    </div>
  );
}
