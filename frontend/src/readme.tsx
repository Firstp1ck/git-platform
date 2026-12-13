import type { ReactNode } from "react";
import { z } from "zod";
import { name, tree } from "./api";

const reasons = {
  too_large: "This README exceeds the preview limit.",
  unsupported: "Only regular files can be previewed.",
  binary: "This README is binary or isn’t UTF-8 text.",
  unavailable: "The README could not be read. Refresh to try again.",
};
const readme = z.discriminatedUnion("kind", [
  z.object({ name, kind: z.literal("text"), text: z.string() }),
  z.object({
    name,
    kind: z.enum(["too_large", "unsupported", "binary", "unavailable"]),
    text: z.null(),
  }),
]);
export const overview = tree.extend({ readme: readme.nullable() });

// Leave every other construct as text, including HTML and image URLs.
function blocks(text: string) {
  const content: ReactNode[] = [];
  let lines: string[] = [];
  let fence = "";
  function flush() {
    if (!lines.length) return;
    const body = lines.join("\n");
    content.push(
      fence ? (
        <pre key={content.length}>
          <code>{body}</code>
        </pre>
      ) : (
        <p key={content.length}>{body}</p>
      ),
    );
    lines = [];
  }
  for (const line of text.split(/\r?\n/)) {
    const marker = /^ {0,3}(`{3,}|~{3,})(.*)$/.exec(line);
    if (marker && (!fence || (marker[1]!.startsWith(fence) && !marker[2]!.trim()))) {
      flush();
      fence = fence ? "" : marker[1]!;
      continue;
    }
    const heading = !fence && /^ {0,3}(#{1,6})[ \t]+(.+)$/.exec(line);
    if (heading) {
      flush();
      const level = heading[1]!.length;
      const Heading = (["h2", "h3", "h4", "h5", "h6", "h6"] as const)[level - 1]!;
      content.push(
        <Heading key={content.length} aria-level={level + 1}>
          {heading[2]}
        </Heading>,
      );
    } else lines.push(line);
  }
  flush();
  return content;
}

export function Readme({
  file,
  items,
}: {
  file: z.infer<typeof readme>;
  items: z.infer<typeof tree>["items"];
}) {
  return (
    <article className="readme" aria-label={file.name}>
      <strong className="subtle">{file.name}</strong>
      {file.kind !== "text" ? (
        <p>
          {file.kind === "unsupported" &&
          items.some((item) => item.name === file.name && item.kind === "blob")
            ? "This README is not valid UTF-8."
            : reasons[file.kind]}
        </p>
      ) : file.name.toLowerCase().endsWith(".md") ? (
        blocks(file.text)
      ) : (
        <pre>{file.text}</pre>
      )}
    </article>
  );
}
