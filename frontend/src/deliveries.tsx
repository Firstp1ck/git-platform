import { useContext, useEffect, useRef, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router";
import { Access, ack, useRead, useWrite } from "./api";
import {
  canRetry,
  deliveries,
  delivery,
  retryDeadline,
  statuses,
  type Delivery,
  type Hooks,
} from "./integrations";
import { cursor, pageLink } from "./routes";
import { CopyValue, Loading, Pages, Problem, WriteProblem } from "./ui";

function EventTime({ date }: { date: string }) {
  return <time dateTime={date}>{date.replace("T", " ").replace(/(\.\d+)?Z$/, " UTC")}</time>;
}

function Outcome({ item }: { item: Delivery["last"] }) {
  return item ? (
    <span>
      {item.outcome}
      {item.http_status && " · HTTP " + item.http_status}
      {item.uncertain && <strong> · Uncertain</strong>}
    </span>
  ) : (
    <span>No attempts</span>
  );
}

export function Deliveries({
  path,
  subscriptions,
  dirty,
}: {
  path: string;
  subscriptions?: Hooks;
  dirty: (value: boolean) => void;
}) {
  const { generation } = useContext(Access);
  const [query] = useSearchParams();
  const navigate = useNavigate();
  const hook = cursor(query, "hook");
  const status = statuses.find((value) => value === query.get("status"));
  const before = cursor(query);
  const selected = cursor(query, "delivery");
  const filters = new URLSearchParams();
  if (hook) filters.set("hook", hook);
  if (status) filters.set("status", status);
  const api = pageLink(path, filters, before);
  const list = useRead(selected ? null : api, deliveries, false, null, { version: generation });
  const previous = useRef(selected);
  const title = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    if (selected || previous.current) title.current?.focus();
    previous.current = selected;
  }, [selected]);
  if (selected)
    return (
      <section className="panel pad stack">
        <h2 ref={title} tabIndex={-1}>
          Delivery #{selected}
        </h2>
        <Link to={pageLink("", query, null, "delivery")}>Back to deliveries</Link>
        <DeliveryDetail
          key={selected}
          path={path + "/" + selected}
          subscriptions={subscriptions}
          dirty={dirty}
        />
      </section>
    );
  const pages = new URLSearchParams({ tab: "integrations", ...Object.fromEntries(filters) });
  return (
    <section className="panel pad stack">
      <h2 ref={title} tabIndex={-1}>
        Delivery history
      </h2>
      <form
        className="row grant"
        key={pages.toString()}
        onSubmit={(e) => {
          e.preventDefault();
          const next = new URLSearchParams({ tab: "integrations" });
          for (const [key, value] of new FormData(e.currentTarget))
            if (value) next.set(key, String(value));
          navigate("?" + next);
        }}
      >
        <label>
          Subscription ID
          <input
            name="hook"
            inputMode="numeric"
            pattern="[1-9][0-9]{0,17}"
            defaultValue={hook ?? ""}
            placeholder="All, including removed"
          />
        </label>
        <label>
          Delivery status
          <select name="status" defaultValue={status ?? ""}>
            <option value="">All statuses</option>
            {statuses.map((value) => (
              <option key={value}>{value}</option>
            ))}
          </select>
        </label>
        <button>Filter deliveries</button>
        {(hook || status || before) && <Link to="?tab=integrations">Clear filters</Link>}
      </form>
      {list.error ? (
        <Problem error={list.error} retry={list.retry} />
      ) : !list.data ? (
        <Loading>Loading deliveries</Loading>
      ) : !list.data.items.length ? (
        <span>
          {filters.size || before ? "No deliveries match this page." : "No deliveries yet."}
        </span>
      ) : (
        list.data.items.map((item) => (
          <article className="record stack" key={item.id}>
            <div className="row">
              <Link to={pageLink("", query, item.id, "delivery")}>
                <strong>
                  Delivery #{item.id} · {item.event}
                </strong>
              </Link>
              <strong className="push">{item.status}</strong>
            </div>
            <div>
              {item.name} · Subscription #{item.hook} · <EventTime date={item.occurred_at} />
            </div>
            <div>
              Attempts {item.attempt_count}/4 · <Outcome item={item.last} />
              {item.next_at && (
                <>
                  {" "}
                  · Next <EventTime date={item.next_at} />
                </>
              )}
            </div>
          </article>
        ))
      )}
      <Pages label="Delivery pages" path={"?" + pages} before={before} next={list.data?.next} />
    </section>
  );
}

function DeliveryDetail({
  path,
  subscriptions,
  dirty,
}: {
  path: string;
  subscriptions?: Hooks;
  dirty: (value: boolean) => void;
}) {
  const { generation, checking } = useContext(Access);
  const { data, error, retry } = useRead(path, delivery, false, null, { version: generation });
  const advance = useWrite(path + "/retry", ack, true);
  const [confirmed, confirm] = useState("");
  const [message, notify] = useState("");
  const [expired, setExpired] = useState(false);
  const eligible = !expired && data && subscriptions && canRetry(data, subscriptions, Date.now());
  const attempt = eligible ? String(data.attempt_count) : "";
  useEffect(() => {
    if (!data || !eligible) return;
    const timer = setTimeout(() => setExpired(true), Math.max(0, retryDeadline(data) - Date.now()));
    return () => clearTimeout(timer);
  }, [data, eligible]);
  useEffect(() => {
    dirty(advance.locked);
    return () => dirty(false);
  }, [dirty, advance.locked]);
  function send() {
    if (!advance.attempt) {
      if (!attempt || confirmed !== attempt || !data || !subscriptions) return;
      // A suspended tab can resume with its deadline timer still queued.
      if (!canRetry(data, subscriptions, Date.now())) {
        setExpired(true);
        return;
      }
    }
    notify("");
    advance.send(
      advance.attempt?.payload ?? { attempt },
      () => {
        confirm("");
        notify("Retry request acknowledged. The delivery worker handles transmission.");
        retry();
      },
      (e) => {
        if (["delivery_unavailable", "destination_changed"].includes(e.code)) {
          confirm("");
          retry();
        }
      },
    );
  }
  return (
    <>
      {message && <span role="status">{message}</span>}
      {error ? (
        <Problem error={error} retry={retry} />
      ) : !data ? (
        <Loading>Loading delivery</Loading>
      ) : (
        <>
          <div className="row">
            <strong>
              {data.event} · Subject #{data.subject_id}
            </strong>
            <strong className="push">{data.status}</strong>
          </div>
          <div>
            {data.name} · Subscription #{data.hook}
            <br />
            Occurred <EventTime date={data.occurred_at} />
            {data.next_at && (
              <div>
                Next attempt <EventTime date={data.next_at} />
              </div>
            )}
          </div>
          <CopyValue label="delivery ID" value={data.delivery} />
          {data.oid && <CopyValue label="commit ID" value={data.oid} />}
          <strong>Attempts {data.attempt_count}/4</strong>
          {data.attempts.map((item) => (
            <div key={item.number} className="record">
              <div>
                #{item.number} · <Outcome item={item} />
              </div>
              <div>
                Started <EventTime date={item.started_at} />
              </div>
              {item.finished_at && (
                <div>
                  Finished <EventTime date={item.finished_at} />
                </div>
              )}
            </div>
          ))}
          {data.attempts.some((a) => a.uncertain) && (
            <span className="notice">
              No conclusive response for an uncertain attempt. The receiver may have processed the
              event.
            </span>
          )}
          {eligible && !advance.locked && (
            <label className="check row">
              <input
                type="checkbox"
                checked={confirmed === attempt}
                onChange={(e) => confirm(e.target.checked ? attempt : "")}
              />
              I understand that retrying may cause duplicate processing.
            </label>
          )}
        </>
      )}
      <WriteProblem {...advance} />
      <div className="row">
        {(eligible || advance.locked) && (
          <button
            className="primary"
            disabled={checking || advance.pending || (!advance.attempt && confirmed !== attempt)}
            onClick={send}
          >
            {advance.pending
              ? "Requesting retry…"
              : advance.attempt
                ? "Retry original request"
                : "Retry delivery now"}
          </button>
        )}
        <button
          disabled={checking || advance.pending}
          onClick={() => {
            confirm("");
            retry();
          }}
        >
          Refresh delivery
        </button>
      </div>
    </>
  );
}
