import { useCallback, useEffect, useState, useRef } from "react";
import { createRoot } from "react-dom/client";
import {
  createBrowserRouter,
  Link,
  Navigate,
  Route,
  RouterProvider,
  Routes,
  useLocation,
  useNavigate,
} from "react-router";
import { Inbox, LogOut, UserRound } from "lucide-react";
import { Access, type Failure, type Session, session, request, useWrite } from "./api";
import { Loading, Missing, Problem } from "./ui";
import { Notifications } from "./notifications";
import { NewRepo, Repositories, Repository } from "./repos";
import "@fontsource/space-grotesk/latin-600.css";
import "@fontsource/ibm-plex-sans/latin-400.css";
import "@fontsource/ibm-plex-sans/latin-600.css";
import "@fontsource/ibm-plex-mono/latin-400.css";
import "./style.css";

const channel = new BroadcastChannel("git-platform-session");
function Brand() {
  return (
    <span className="brand row">
      <svg width="34" height="34" viewBox="0 0 34 34" aria-hidden="true">
        <rect width="34" height="34" rx="9" fill="currentColor" />
        <path d="M10 8v18m14-18v2c0 8-14 4-14 13" stroke="white" strokeWidth="2.5" fill="none" />
        {[
          [10, 9],
          [24, 9],
          [10, 25],
        ].map(([x, y], i) => (
          <circle key={i} cx={x} cy={y} r="3.3" fill="white" />
        ))}
      </svg>
      Git Platform
    </span>
  );
}

function Login({ change, message }: { change: (value: Session) => void; message: string }) {
  const login = useWrite("/login", session);
  return (
    <main className="signin">
      <section className="panel">
        <div className="mast">
          <Brand />
          <svg viewBox="0 0 190 90" aria-hidden="true">
            <path d="M10 0v90m30 0V69C40 34 150 71 150 12V0m-40 0v90m40-70c0 40 33 28 33 70" />
            <circle cx="110" cy="49" r="6" />
            <circle cx="40" cy="71" r="6" />
            <circle cx="150" cy="15" r="6" />
          </svg>
        </div>
        <form
          className="stack pad"
          onSubmit={(e) => {
            e.preventDefault();
            const fields = new FormData(e.currentTarget);
            login.send(
              {
                username: String(fields.get("username")),
                password: String(fields.get("password")),
              },
              change,
            );
          }}
        >
          <h1>Sign in</h1>
          {message && <p role="status">{message}</p>}
          <label>
            Username
            <input
              name="username"
              autoComplete="username"
              required
              autoCapitalize="none"
              spellCheck={false}
            />
          </label>
          <label>
            Password
            <input name="password" type="password" autoComplete="current-password" required />
          </label>
          {login.error && <Problem error={login.error} />}
          <button className="primary" disabled={login.pending}>
            {login.pending ? "Signing in…" : "Sign in"}
          </button>
        </form>
      </section>
    </main>
  );
}

function Account({ user, change }: { user: string; change: (value: Session) => void }) {
  const logout = useWrite("/logout", session);
  return (
    <header>
      <div className="frame row">
        <Link to="/" aria-label="Git Platform home">
          <Brand />
        </Link>
        <Link className="row push" to="/notifications">
          <Inbox />
          Inbox
        </Link>
        <span className="row account">
          <UserRound />
          {user}
        </span>
        <button onClick={() => logout.send({}, change)} disabled={logout.pending}>
          <LogOut />
          {logout.pending ? "Signing out…" : "Sign out"}
        </button>
        {logout.error && <Problem error={logout.error} />}
      </div>
    </header>
  );
}
function App() {
  const [account, setAccount] = useState<Session>();
  const [error, setError] = useState<Failure>();
  const [message, setMessage] = useState("");
  const [signedOut, setSignedOut] = useState(false);
  const [epoch, setEpoch] = useState(0);
  const [denied, setDenied] = useState("");
  const location = useLocation();
  const navigate = useNavigate();
  const key = useRef(location.key);
  key.current = location.key;
  const refresh = useCallback(() => {
    setAccount(undefined);
    setError(undefined);
    setEpoch((n) => n + 1);
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    request("/session", session, { signal: controller.signal }).then(
      (value) => {
        if (!controller.signal.aborted) setAccount(value);
      },
      (error) => {
        if (!controller.signal.aborted) setError(error);
      },
    );
    channel.onmessage = refresh;
    function restored(e: PageTransitionEvent) {
      if (e.persisted) refresh();
    }
    window.addEventListener("pageshow", restored);
    return () => {
      controller.abort();
      channel.onmessage = null;
      window.removeEventListener("pageshow", restored);
    };
  }, [epoch, refresh]);
  const renew = useCallback(() => {
    request("/session", session).then(
      (next) => {
        if (next.user !== account?.user) return refresh();
        setAccount((current) => (current?.user === next.user ? next : current));
        setError(undefined);
      },
      (problem: Failure) => {
        if (problem.code === "auth_required") refresh();
        else setError(problem);
      },
    );
  }, [account?.user, refresh]);
  const fail = useCallback(
    (problem: Failure) => {
      if (problem.code === "auth_required" && account?.user) {
        setMessage("Your session ended. Sign in again.");
        refresh();
      }
      if (problem.code === "repository_not_found") setDenied(key.current);
      if (problem.code === "csrf_failed") renew();
    },
    [account?.user, refresh, renew],
  );
  useEffect(() => {
    document.querySelector<HTMLElement>("#main")?.focus({ preventScroll: true });
    window.scrollTo(0, 0);
  }, [location.pathname]);
  function change(next: Session) {
    setMessage("");
    setError(undefined);
    setAccount(next);
    setDenied("");
    setSignedOut(!next.user);
    channel.postMessage("changed");
  }
  useEffect(() => {
    if (
      account &&
      !account.user &&
      (location.pathname === "/" || (signedOut && location.pathname !== "/login"))
    )
      navigate("/login", { replace: true });
  }, [account, location.pathname, navigate, signedOut]);
  if (!account)
    return (
      <main className="frame">
        {error ? <Problem error={error} retry={refresh} /> : <Loading>Checking session</Loading>}
      </main>
    );
  const { user } = account;
  return (
    <Access.Provider value={{ user, csrf: account.csrf, fail }}>
      {!user ? (
        <Login change={change} message={signedOut ? "Signed out." : message} />
      ) : (
        <>
          <a className="skip" href="#main">
            Skip to content
          </a>
          <Account user={user} change={change} />
          <main className="frame" tabIndex={-1} id="main">
            {error && (
              <Problem error={error} retry={renew}>
                Could not refresh the session. Retry before posting.
              </Problem>
            )}
            {denied === location.key ? (
              <section className="panel pad">
                <h1>Repository unavailable</h1>
                <p role="alert">The repository does not exist or you no longer have access.</p>
                <Link to="/">Back to repositories</Link>
              </section>
            ) : (
              <Routes>
                <Route path="/login" element={<Navigate to="/" replace />} />
                <Route path="/" element={<Repositories />} />
                <Route path="/notifications" element={<Notifications />} />
                <Route path="/new" element={<NewRepo user={user} />} />
                <Route path="/repos/:id/*" element={<Repository />} />
                <Route path="*" element={<Missing />} />
              </Routes>
            )}
          </main>
        </>
      )}
    </Access.Provider>
  );
}
const router = createBrowserRouter([{ path: "*", Component: App }]);
createRoot(document.getElementById("root")!).render(<RouterProvider router={router} />);
