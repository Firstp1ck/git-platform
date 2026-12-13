import { Monitor, Moon, Sun } from "lucide-react";
import { createContext, useContext, useEffect, useState } from "react";

const storageKey = "git-platform-theme";
const choices = [
  ["system", "System", Monitor],
  ["light", "Light", Sun],
  ["dark", "Dark", Moon],
] as const;
type Theme = (typeof choices)[number][0];

function preference(value: string | null | undefined): Theme {
  return value === "light" || value === "dark" ? value : "system";
}

export function useDeviceTheme() {
  const [dark, setDark] = useState(() => matchMedia("(prefers-color-scheme: dark)").matches);
  useEffect(() => {
    const query = matchMedia("(prefers-color-scheme: dark)");
    function update() {
      setDark(query.matches);
    }
    update();
    query.addEventListener("change", update);
    return () => query.removeEventListener("change", update);
  }, []);
  const [theme, setTheme] = useState(() => preference(document.documentElement.dataset.theme));

  function apply(next: Theme) {
    document.documentElement.dataset.theme = next;
    setTheme(next);
  }

  useEffect(() => {
    function sync(event: StorageEvent) {
      if (event.key === storageKey || event.key === null) apply(preference(event.newValue));
    }
    window.addEventListener("storage", sync);
    return () => window.removeEventListener("storage", sync);
  }, []);

  function choose(next: Theme) {
    apply(next);
    try {
      if (next === "system") localStorage.removeItem(storageKey);
      else localStorage.setItem(storageKey, next);
    } catch {
      // Keep the choice for this page when browser storage is disabled.
    }
  }

  const mode: "light" | "dark" = theme === "system" ? (dark ? "dark" : "light") : theme;
  return { theme, choose, mode };
}

export const DeviceTheme = createContext<ReturnType<typeof useDeviceTheme> | null>(null);

export function ThemePicker() {
  const { theme, choose } = useContext(DeviceTheme)!;
  return (
    <div className="theme-picker" role="radiogroup" aria-label="Theme">
      {choices.map(([value, label, Icon]) => (
        <label key={value} title={label === "System" ? "Use system theme" : label + " theme"}>
          <input
            type="radio"
            name="theme"
            aria-label={label}
            value={value}
            checked={theme === value}
            onChange={() => choose(value)}
          />
          <Icon aria-hidden="true" />
        </label>
      ))}
    </div>
  );
}
