import { useContext, useState } from "react";
import { Access, ack, type Failure, useWrite, validLength } from "./api";
import { WriteProblem } from "./ui";

export function validBody(value: string) {
  return !!value.trim() && validLength(value, 4000);
}
export const bodyHint = "Enter a message of up to 4,000 characters.";

export function useChange(
  refresh: () => void,
  rejected: (error: Failure) => void,
  permitted = true,
) {
  const { checking } = useContext(Access);
  const write = useWrite("", ack, true, permitted || checking);
  const [label, setLabel] = useState("");
  const [saved, setSaved] = useState(false);
  function change(path: string, fields: Record<string, string>, action: string) {
    setLabel(action);
    setSaved(false);
    write.send(
      fields,
      () => {
        setSaved(true);
        refresh();
      },
      rejected,
      path,
    );
  }
  const { attempt, pending, locked } = write;
  const feedback = !checking && (
    <>
      <WriteProblem {...write} />
      {permitted && attempt && !pending && (
        <button type="button" onClick={() => change(attempt.path, attempt.payload, label)}>
          Retry {label}
        </button>
      )}
      {pending && <p role="status">{label}…</p>}
      {saved && <p role="status">Change confirmed.</p>}
    </>
  );
  return { change, locked, feedback };
}
