import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { Failure, request, useRead } from "./api";
import { appearance, catalog, fallback, resolveTheme, type Appearance, type Mode } from "./palette";
import { renderPalette } from "./palette-render";

export const appearancePath = "/account/appearance";
export function optionalChannel(name: string) {
  try {
    return new BroadcastChannel(name);
  } catch {
    return null;
  }
}

// This hook lives above Access. Optional routes on an older server must not
// trigger the app's session and repository failure handlers.
export function useAppearance(user: string | null | undefined, mode: Mode) {
  const shared = useRead("/themes", catalog);
  const [saved, setSaved] = useState<Appearance>();
  const [error, setError] = useState<Failure>();
  const [loading, setLoading] = useState(false);
  const [guardSignOut, setGuardSignOut] = useState(false);
  const active = useRef<AbortController | null>(null);
  const minimum = useRef(0);
  const channel = useRef<BroadcastChannel | null>(null);
  const refresh = useCallback(() => {
    if (!user) return;
    active.current?.abort();
    const controller = new AbortController();
    active.current = controller;
    const { signal } = controller;
    setLoading(true);
    setError(undefined);
    request(appearancePath, appearance, { signal }).then(
      (value) => {
        if (signal.aborted) return;
        if (value.user !== user) {
          setSaved(undefined);
          setError(new Failure("account_changed", "Your account changed. Reload the page."));
        } else if (value.version < minimum.current) {
          setError(new Failure("stale", "The latest appearance is unavailable. Try again."));
        } else {
          minimum.current = value.version;
          setSaved(value);
        }
        setLoading(false);
      },
      (problem: Failure) => {
        if (signal.aborted) return;
        if (problem.status === 401 || problem.status === 403) setSaved(undefined);
        setError(problem);
        setLoading(false);
      },
    );
  }, [user]);

  useLayoutEffect(() => {
    minimum.current = 0;
    setSaved(undefined);
    setError(undefined);
    refresh();
    return () => active.current?.abort();
  }, [refresh]);
  useEffect(() => {
    if (!user) return;
    const updates = optionalChannel("git-platform-appearance");
    channel.current = updates;
    if (updates) updates.onmessage = refresh;
    return () => {
      updates?.close();
      channel.current = null;
    };
  }, [user, refresh]);

  function committed(version: number) {
    minimum.current = Math.max(minimum.current, version);
    refresh();
    channel.current?.postMessage("changed");
  }

  const account = saved?.user === user ? saved : undefined;
  const library = shared.data?.configuration === "ready" ? shared.data : fallback;
  const { theme } = resolveTheme(library, account?.settings, mode);
  useLayoutEffect(() => {
    const { variables } = renderPalette(theme.palette, mode);
    const style = document.documentElement.style;
    for (const [key, value] of Object.entries(variables)) style.setProperty(key, value);
    return () => {
      for (const key of Object.keys(variables)) style.removeProperty(key);
    };
  }, [theme, mode]);
  return {
    shared,
    library,
    account,
    error,
    loading,
    refresh,
    committed,
    mode,
    guardSignOut,
    setGuardSignOut,
  };
}
export type AppearanceState = ReturnType<typeof useAppearance>;
