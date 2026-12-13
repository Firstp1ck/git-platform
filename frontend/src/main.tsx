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
} from "react-router";
import { Inbox, LogOut, UserRound } from "lucide-react";
import { Access, ack, type Failure, type Session, session, request, useWrite } from "./api";
import { Loading, Missing, More, Problem, useConfirmation } from "./ui";
import { Notifications } from "./notifications";
import { Account } from "./account";
import { returnTarget, signIn } from "./routes";
import { Explore } from "./repo-list";
import { Library, Feed } from "./library-pages";
import { PinEditor } from "./pins";
import { Alias, Activity, Profile } from "./people";
import { CodeSearch } from "./code-search";
import { NewRepo, Repository } from "./repos";
import { DeviceTheme, ThemePicker, useDeviceTheme } from "./theme";
import { optionalChannel, useAppearance } from "./appearance-state";
import { AppearancePage } from "./appearance";
import "@fontsource/space-grotesk/latin-600.css";
import "@fontsource/ibm-plex-sans/latin-400.css";
import "@fontsource/ibm-plex-sans/latin-600.css";
import "@fontsource/ibm-plex-mono/latin-400.css";
import "./style.css";

const channel = optionalChannel("git-platform-session");
function Brand() {
  return (
    <span className="brand row">
      <svg width="34" height="34" viewBox="0 0 34 34" aria-hidden="true">
        <rect width="34" height="34" rx="9" fill="var(--accent)" />
        <path
          d="M10 8v18m14-18v2c0 8-14 4-14 13"
          stroke="currentColor"
          strokeWidth="2.5"
          fill="none"
        />
        {[
          [10, 9],
          [24, 9],
          [10, 25],
        ].map(([x, y], i) => (
          <circle key={i} cx={x} cy={y} r="3.3" fill="currentColor" />
        ))}
      </svg>
      Git Platform
    </span>
  );
}

function Login({
  change,
  message,
  recover,
}: {
  change: (value: Session) => void;
  message: string;
  recover: boolean;
}) {
  const { search } = useLocation();
  const reset = useWrite("/recover", ack);
  const [done, setDone] = useState(false);
  const [invalid, setInvalid] = useState(false);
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
        {done ? (
          <section className="stack pad">
            <h1>Password changed</h1>
            <p role="status">
              Previous sessions and tokens were revoked. Sign in with your new password.
            </p>
            <Link className="button primary" to={"/login" + search}>
              Sign in
            </Link>
          </section>
        ) : (
          <form
            method="post"
            className="stack pad"
            onSubmit={(e) => {
              e.preventDefault();
              const fields = new FormData(e.currentTarget);
              if (recover) {
                const password = String(fields.get("password"));
                if (
                  !password.trim() ||
                  Array.from(password).length < 12 ||
                  Array.from(password).length > 256
                ) {
                  setInvalid(true);
                  e.currentTarget.querySelector<HTMLInputElement>('[name="password"]')?.focus();
                  return;
                }
                reset.send(
                  {
                    username: String(fields.get("username")),
                    code: String(fields.get("code")),
                    password,
                  },
                  () => {
                    channel?.postMessage("changed");
                    setDone(true);
                  },
                );
                return;
              }
              login.send(
                {
                  username: String(fields.get("username")),
                  password: String(fields.get("password")),
                },
                change,
              );
            }}
          >
            <h1>{recover ? "Recover account" : "Sign in"}</h1>
            {recover && (
              <p>
                Use a single-use recovery code to change your password. This signs you out
                everywhere and revokes all tokens.
              </p>
            )}
            {!recover && message && <p role="status">{message}</p>}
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
            {recover && (
              <label>
                Recovery code
                <input name="code" type="password" autoComplete="off" required />
              </label>
            )}
            <label>
              {recover ? "New password" : "Password"}
              <input
                name="password"
                type="password"
                autoComplete={recover ? "new-password" : "current-password"}
                required
                aria-invalid={invalid}
                onChange={() => setInvalid(false)}
              />
            </label>
            {recover && (
              <p className="hint" role={invalid ? "alert" : undefined}>
                Use a nonblank password of 12–256 characters.
              </p>
            )}
            {login.error && <Problem error={login.error} />}
            {reset.error && (
              <Problem error={reset.error}>
                {reset.error.uncertain &&
                  "The password may have changed. Try signing in with the new password before using the code again."}
              </Problem>
            )}
            {recover ? (
              <button className="primary" disabled={reset.pending}>
                {reset.pending ? "Changing password…" : "Reset password"}
              </button>
            ) : (
              <button className="primary" disabled={login.pending}>
                {login.pending ? "Signing in…" : "Sign in"}
              </button>
            )}
            <div className="row">
              <Link to="/explore">Explore</Link>
              <Link className="push" to={(recover ? "/login" : "/recover") + search}>
                {recover ? "Back to sign in" : "Recover account"}
              </Link>
            </div>
          </form>
        )}
      </section>
      <ThemePicker />
    </main>
  );
}

function Header({
  user,
  change,
  guardSignOut,
}: {
  user: string | null;
  change: (value: Session) => void;
  guardSignOut: boolean;
}) {
  const location = useLocation();
  const current = (path: string) => (location.pathname === path ? "page" : undefined);
  const logout = useWrite("/logout", session);
  const confirmation = useConfirmation<boolean>();
  useEffect(() => {
    if (!guardSignOut) confirmation.dismiss();
  }, [guardSignOut, confirmation.dismiss]);
  return (
    <header>
      <div className="frame row">
        <Link to="/" aria-label="Git Platform home">
          <Brand />
        </Link>
        <Link className="push" to="/explore" aria-current={current("/explore")}>
          Explore
        </Link>
        {user ? (
          <>
            <Link className="row" to="/notifications" aria-current={current("/notifications")}>
              <Inbox />
              Inbox
            </Link>
            <More
              label="Menu"
              active={
                current("/activity")
                  ? "Activity"
                  : current("/starred")
                    ? "Starred"
                    : current("/account")
                      ? "Account"
                      : undefined
              }
            >
              <Link to="/activity" aria-current={current("/activity")}>
                Activity
              </Link>
              <Link to="/starred" aria-current={current("/starred")}>
                Starred
              </Link>
              <Link
                className="row account"
                to="/account"
                aria-current={current("/account")}
                aria-label={"Account for " + user}
              >
                <UserRound />
                {user}
              </Link>
              <ThemePicker />
              <button
                onClick={(e) => {
                  if (guardSignOut) confirmation.open(true, e.currentTarget);
                  else logout.send({}, change);
                }}
                disabled={logout.pending || confirmation.choice}
              >
                <LogOut />
                {logout.pending ? "Signing out…" : "Sign out"}
              </button>
            </More>
            {logout.error && <Problem error={logout.error} />}
          </>
        ) : (
          <>
            <ThemePicker />
            <Link className="button" to={signIn(location)}>
              Sign in
            </Link>
          </>
        )}
      </div>
      {guardSignOut && confirmation.choice && (
        <div className="frame row" role="alert">
          Signing out discards appearance edits. A submitted save may still finish.
          <button
            ref={confirmation.cancel}
            onClick={confirmation.dismiss}
            disabled={logout.pending}
          >
            Keep editing
          </button>
          <button
            className="danger"
            disabled={logout.pending}
            onClick={() => logout.send({}, change)}
          >
            Discard and sign out
          </button>
        </div>
      )}
    </header>
  );
}
function App() {
  const device = useDeviceTheme();
  return (
    <DeviceTheme.Provider value={device}>
      <SessionApp mode={device.mode} />
    </DeviceTheme.Provider>
  );
}
function SessionApp({ mode }: { mode: "light" | "dark" }) {
  const [account, setAccount] = useState<Session>();
  const appearance = useAppearance(account?.user, mode);
  const [error, setError] = useState<Failure>();
  const [message, setMessage] = useState("");
  const [signedOut, setSignedOut] = useState("");
  const [epoch, setEpoch] = useState(0);
  const [denied, setDenied] = useState("");
  const [authDenied, setAuthDenied] = useState("");
  const location = useLocation();

  const previousCode = useRef<{ pathname: string; search: string } | undefined>(undefined);
  useEffect(() => {
    previousCode.current =
      account?.user !== undefined &&
      denied !== location.key &&
      /^\/repos\/\d+$/.test(location.pathname)
        ? { pathname: location.pathname, search: location.search }
        : undefined;
  }, [account?.user, location, denied]);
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
    if (channel) channel.onmessage = refresh;
    function restored(e: PageTransitionEvent) {
      if (e.persisted) refresh();
    }
    window.addEventListener("pageshow", restored);
    return () => {
      controller.abort();
      if (channel) channel.onmessage = null;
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
      if (problem.code === "auth_required") {
        setAuthDenied(key.current);
        setSignedOut("");
        setMessage(account?.user ? "Your session ended. Sign in again." : "Sign in to continue.");
        if (account?.user) refresh();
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
    setAuthDenied("");
    setSignedOut(next.user ? "" : location.key);
    channel?.postMessage("changed");
  }
  if (!account)
    return (
      <main className="frame">
        {error ? <Problem error={error} retry={refresh} /> : <Loading>Checking session</Loading>}
      </main>
    );
  const { user } = account;
  const recover = location.pathname === "/recover";
  const login = location.pathname === "/login";
  const redirect = <Navigate to={signIn(location)} replace />;
  const deniedRepo =
    (authDenied === location.key || denied === location.key) &&
    /^\/(repos\/|r\/|search\/code\/?$)/i.test(location.pathname);
  if (!user && signedOut === location.key) return <Navigate to="/login" replace />;
  if (user && (recover || login))
    return <Navigate to={recover ? "/account" : returnTarget(location.search)} replace />;
  if (
    !user &&
    (location.pathname === "/" || deniedRepo || (authDenied === location.key && !login && !recover))
  )
    return redirect;
  return (
    <Access.Provider value={{ user, csrf: account.csrf, fail }}>
      {login || recover ? (
        <Login
          key={location.pathname}
          change={change}
          recover={recover}
          message={signedOut ? "Signed out." : message}
        />
      ) : (
        <>
          <a className="skip" href="#main">
            Skip to content
          </a>
          <Header user={user} change={change} guardSignOut={appearance.guardSignOut} />
          <main className="frame" tabIndex={-1} id="main" key={user}>
            {error && (
              <Problem error={error} retry={renew}>
                Could not refresh the session. Retry before posting.
              </Problem>
            )}
            {deniedRepo ? (
              <section className="panel pad">
                <h1>Repository unavailable</h1>
                <p role="alert">The repository does not exist or you no longer have access.</p>
                <Link to="/">Back to repositories</Link>
                {location.pathname.startsWith("/repos/") && (
                  <p>
                    If a fork was interrupted, check{" "}
                    <Link to="/account">pending forks on Account</Link>.
                  </p>
                )}
              </section>
            ) : (
              <Routes>
                <Route path="/" element={<Library />} />
                <Route path="/explore" element={<Explore />} />
                <Route path="/account" element={user ? <Account user={user} /> : redirect} />
                <Route path="/feed" element={user ? <Feed key={location.key} /> : redirect} />
                <Route
                  path="/account/appearance"
                  element={user ? <AppearancePage state={appearance} /> : redirect}
                />
                <Route path="/account/pins" element={user ? <PinEditor /> : redirect} />
                <Route path="/activity" element={user ? <Activity /> : redirect} />
                <Route path="/starred" element={user ? <Library key="stars" stars /> : redirect} />
                <Route path="/people/:user" element={<Profile />} />
                <Route path="/r/:owner/:name" element={<Alias />} />
                <Route
                  path="/search/code"
                  element={<CodeSearch previous={previousCode.current} />}
                />
                <Route path="/notifications" element={user ? <Notifications /> : redirect} />
                <Route path="/new" element={user ? <NewRepo user={user} /> : redirect} />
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
