import { Failure, responseFailure } from "./api";
import { maxSize, receipt, type FileInfo } from "./distribution";

export const unavailable =
  "File transfers require SHA-256. Open the site over HTTPS or on loopback.";
export const transferLimit = 60000;
export function canVerify() {
  return !!globalThis.crypto?.subtle?.digest;
}
export async function checksum(bytes: ArrayBuffer) {
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(digest), (n) => n.toString(16).padStart(2, "0")).join("");
}
export function uploadHeader(fields: Record<string, string>) {
  const json = new TextEncoder().encode(JSON.stringify(fields));
  if (json.length > (4096 * 3) / 4)
    throw new Failure(
      "invalid_input",
      "The upload details are too long. Shorten the name or select a shorter reference.",
    );
  return btoa(String.fromCharCode(...json))
    .replaceAll("+", "-")
    .replaceAll("/", "_")
    .replace(/=+$/, "");
}

export type Upload = { bytes: ArrayBuffer; header: string };
// File reads and Web Crypto do not accept AbortSignal. A late result must not start
// a request after the transfer deadline or a user cancellation.
async function interruptible<T>(work: Promise<T>, signal: AbortSignal) {
  signal.throwIfAborted();
  let abort: () => void;
  const stopped = new Promise<never>((_, reject) => {
    abort = () => reject(signal.reason);
    signal.addEventListener("abort", abort, { once: true });
  });
  try {
    return await Promise.race([work, stopped]);
  } finally {
    signal.removeEventListener("abort", abort!);
  }
}
export async function prepare(
  file: File,
  fields: Record<string, string>,
  signal?: AbortSignal,
): Promise<Upload> {
  if (!file.size || file.size > maxSize)
    throw new Failure("invalid_input", "Choose a file from 1 byte to 16 MiB.");
  const read = file.arrayBuffer();
  const bytes = await (signal ? interruptible(read, signal) : read);
  if (bytes.byteLength !== file.size)
    throw new Failure("digest_mismatch", "The file changed. Choose it again.");
  const digest = checksum(bytes);
  const sha256 = await (signal ? interruptible(digest, signal) : digest);
  return { bytes, header: uploadHeader({ ...fields, size: String(file.size), sha256 }) };
}

function mismatch() {
  return new Failure(
    "digest_mismatch",
    "The file size or SHA-256 checksum does not match. No file was saved.",
  );
}
async function bounded(response: Response, limit: number) {
  const reader = response.body?.getReader();
  if (!reader) throw mismatch();
  const bytes = new Uint8Array(limit);
  let offset = 0;
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return offset === limit ? bytes.buffer : bytes.buffer.slice(0, offset);
    if (offset + value.length > limit) {
      void reader.cancel().catch(() => {});
      throw mismatch();
    }
    bytes.set(value, offset);
    offset += value.length;
  }
}

export async function verify(
  response: Response,
  file: Pick<FileInfo, "size" | "sha256">,
  verifying: () => void,
) {
  if (
    !response.ok ||
    response.status !== 200 ||
    file.size < 1 ||
    file.size > maxSize ||
    response.headers.get("Content-Length") !== String(file.size) ||
    response.headers.get("X-Content-SHA256") !== file.sha256 ||
    response.headers.get("Content-Type")?.split(";")[0] !== "application/octet-stream"
  ) {
    void response.body?.cancel().catch(() => {});
    throw mismatch();
  }
  const bytes = await bounded(response, file.size);
  verifying();
  if (bytes.byteLength !== file.size || (await checksum(bytes)) !== file.sha256) throw mismatch();
  return bytes;
}

async function metadata(response: Response, path: string, post: boolean) {
  let data: unknown;
  try {
    data = JSON.parse(new TextDecoder().decode(await bounded(response, 65536)));
  } catch {
    data = null;
  }
  if (!response.ok) throw responseFailure(path, response, data, post);
  return data;
}

export async function sendFile(path: string, upload: Upload, csrf: string, signal: AbortSignal) {
  const response = await fetch("/api/v1" + path, {
    method: "POST",
    signal,
    mode: "same-origin",
    cache: "no-store",
    redirect: "error",
    headers: {
      "Content-Type": "application/octet-stream",
      "X-CSRFToken": csrf,
      "X-Upload-Metadata": upload.header,
    },
    body: upload.bytes,
  });
  const result = receipt.safeParse(await metadata(response, path, true));
  if (!result.success)
    throw new Failure("bad_response", "Could not verify the upload receipt.", true);
  return result.data;
}

export async function receive(
  path: string,
  file: Pick<FileInfo, "size" | "sha256">,
  signal: AbortSignal,
  verifying: () => void,
) {
  const response = await fetch("/api/v1" + path, {
    signal,
    mode: "same-origin",
    cache: "no-store",
    redirect: "error",
  });
  if (!response.ok) await metadata(response, path, false);
  return interruptible(verify(response, file, verifying), signal);
}
