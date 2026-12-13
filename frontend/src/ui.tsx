import { Check, Copy, Globe, LockKeyhole, RefreshCw, TriangleAlert } from "lucide-react";
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { Link, useBlocker } from "react-router";

import type { Failure } from "./api";

export function Loading({ children }: { children: ReactNode }) {
  return (
    <p className="notice" role="status">
      {children}…
    </p>
  );
}
export function Problem({
  error,
  retry,
  children,
}: {
  error: Failure;
  retry?: () => void;
  children?: ReactNode;
}) {
  return (
    <div className="problem row" role="alert">
      <TriangleAlert />
      <span>{error.message}</span>
      {children}
      {retry && (
        <button type="button" onClick={retry}>
          <RefreshCw />
          Retry
        </button>
      )}
    </div>
  );
}
export function Missing() {
  return (
    <div className="panel pad">
      <h1>Page not found</h1>
      <Link to="/">Back to repositories</Link>
    </div>
  );
}
export function Privacy({ visibility = "private" }: { visibility?: "public" | "private" }) {
  if (visibility === "public")
    return (
      <span className="subtle row">
        <Globe />
        Public
      </span>
    );
  return (
    <span className="subtle row">
      <LockKeyhole />
      Private
    </span>
  );
}
export function Pages({
  path,
  before,
  next,
  label,
}: {
  path: string;
  before: string | null;
  next?: number | null;
  label: string;
}) {
  return (
    <nav className="row pages" aria-label={label}>
      {before && <Link to={path}>Newest</Link>}
      {next && (
        <Link
          className="button push"
          to={path + (path.includes("?") ? "&" : "?") + "before=" + next}
        >
          Older
        </Link>
      )}
    </nav>
  );
}

export function CopyValue({
  value,
  label,
  short = false,
  iconOnly = false,
}: {
  value: string;
  label: string;
  short?: boolean;
  iconOnly?: boolean;
}) {
  return <Clipboard key={value} value={value} label={label} short={short} iconOnly={iconOnly} />;
}
function Clipboard({
  value,
  label,
  short,
  iconOnly,
}: {
  value: string;
  label: string;
  short: boolean;
  iconOnly: boolean;
}) {
  const [status, setStatus] = useState<"copied" | "manual" | "">("");
  useEffect(() => {
    if (status !== "copied") return;
    const timer = setTimeout(() => setStatus(""), 2000);
    return () => clearTimeout(timer);
  }, [status]);
  const manual = status === "manual";
  const text = useRef<HTMLElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (manual && document.activeElement === button.current) text.current?.focus();
  }, [manual]);
  const [pending, setPending] = useState(false);
  async function copy() {
    if (pending) return;
    setStatus("");
    setPending(true);
    try {
      await navigator.clipboard.writeText(value);
      setStatus("copied");
    } catch {
      setStatus("manual");
    } finally {
      setPending(false);
    }
  }
  return (
    <span className="copy">
      <code
        ref={text}
        hidden={iconOnly && !manual}
        title={short ? value : undefined}
        tabIndex={manual ? 0 : undefined}
        onFocus={(e) => window.getSelection()?.selectAllChildren(e.currentTarget)}
      >
        {short && !manual ? value.slice(0, 8) : value}
      </code>
      <button
        type="button"
        className="icon"
        title={"Copy " + label}
        aria-label={"Copy " + label}
        ref={button}
        aria-disabled={pending}
        aria-busy={pending}
        onClick={copy}
      >
        {status === "copied" ? <Check /> : <Copy />}
      </button>
      <span role="status" className={manual ? "manual" : "sr"}>
        {pending
          ? "Copying…"
          : manual
            ? "Select the text and copy it manually."
            : status
              ? "Copied"
              : ""}
      </span>
    </span>
  );
}
export function WriteProblem({
  error,
  attempt,
}: {
  error?: Failure;
  attempt?: { request_id: string };
}) {
  return (
    <>
      {error && <Problem error={error} />}
      {attempt && (
        <div className="notice" role="status">
          The result is uncertain. Retry the same submission to check it without creating a
          duplicate. <CopyValue value={attempt.request_id} label="request ID" />
        </div>
      )}
    </>
  );
}

export function useConfirmation<T>() {
  const [choice, choose] = useState<T>();
  const cancel = useRef<HTMLButtonElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const previous = useRef<T | undefined>(undefined);
  useEffect(() => {
    if (choice !== undefined) cancel.current?.focus();
    else if (previous.current !== undefined) trigger.current?.focus();
    previous.current = choice;
  }, [choice]);
  return {
    choice,
    open: (value: T, button: HTMLButtonElement) => {
      trigger.current = button;
      choose(value);
    },
    cancel,
    dismiss: useCallback(() => choose(undefined), []),
  };
}

export function LeaveGuard({
  active,
  within,
  message = "Leaving clears this draft. Any submission may still finish.",
}: {
  active: boolean;
  within?: string | ((path: string, search: string) => boolean);
  message?: string;
}) {
  const blocker = useBlocker(
    ({ nextLocation }) =>
      active &&
      !(typeof within === "function"
        ? within(nextLocation.pathname, nextLocation.search)
        : nextLocation.pathname === within),
  );
  const notice = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!active) return;
    function warn(event: BeforeUnloadEvent) {
      event.preventDefault();
      event.returnValue = true;
    }
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [active]);
  useEffect(() => {
    if (blocker.state === "blocked") {
      if (active) notice.current?.focus();
      else blocker.reset();
    }
  }, [blocker, active]);
  return blocker.state === "blocked" ? (
    <div className="problem row" ref={notice} tabIndex={-1} role="alert">
      {message}
      <button type="button" onClick={() => blocker.reset()}>
        Stay
      </button>
      <button type="button" onClick={() => blocker.proceed()}>
        Leave page
      </button>
    </div>
  ) : null;
}

export function Timestamp({ date }: { date: string }) {
  return (
    <time dateTime={date} title={date}>
      {new Date(date).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" })}
    </time>
  );
}

export function Person({ user }: { user: string }) {
  return <Link to={"/people/" + encodeURIComponent(user)}>{user}</Link>;
}

export function More({
  label,
  active,
  children,
}: {
  label: string;
  active?: string;
  children: ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  return (
    <div
      className="more"
      onBlur={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget)) setOpen(false);
      }}
      onKeyDown={(event) => {
        if (open && event.key === "Escape") {
          trigger.current?.focus();
          setOpen(false);
        }
      }}
    >
      <button
        type="button"
        className="toggle"
        ref={trigger}
        aria-expanded={open}
        aria-label={active ? active + ", " + label : label}
        onClick={() => setOpen(!open)}
      >
        {active || label}
        <span aria-hidden="true">⌄</span>
      </button>
      <div
        className={"options row" + (open ? " expanded" : "")}
        onClick={(e) => {
          if (
            open &&
            e.target instanceof Element &&
            e.target.closest("a") &&
            !e.ctrlKey &&
            !e.metaKey &&
            !e.shiftKey
          ) {
            trigger.current?.focus();
            setOpen(false);
          }
        }}
      >
        {children}
      </div>
    </div>
  );
}

export function OneTime({
  label,
  value,
  done,
}: {
  label: string;
  value: string;
  done: () => void;
}) {
  const panel = useRef<HTMLDivElement>(null);
  useEffect(() => panel.current?.focus(), []);
  return (
    <div className="stack notice" tabIndex={-1} ref={panel}>
      <strong role="status">Save your {label} now. It won’t be shown again.</strong>
      <CopyValue value={value} label={label} />
      <button onClick={done}>I’ve saved it</button>
    </div>
  );
}
