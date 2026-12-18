// Feed one NewJobRequest to Runner.Worker over its spawnclient pipes.
//
// Usage: node worker-driver.mjs <pipe-to-worker> <pipe-from-worker> <job.json> [cancel-after-ms]
//
// Framing follows ProcessChannel/StreamString: int32 LE message type, int32
// LE byte length, UTF-16LE body. With cancel-after-ms, a CancelRequest
// (type 2) follows after that delay. The worker's exit code is the result.
import { openSync, writeSync, readFileSync, closeSync } from "node:fs";

const [toWorker, , jobPath, cancelAfter] = process.argv.slice(2);
const frame = (type, body) => {
  const text = Buffer.from(body, "utf16le");
  const head = Buffer.alloc(8);
  head.writeInt32LE(type, 0);
  head.writeInt32LE(text.length, 4);
  return Buffer.concat([head, text]);
};
const fd = openSync(toWorker, "w");
writeSync(fd, frame(1, readFileSync(jobPath, "utf8")));
if (cancelAfter) {
  setTimeout(() => { writeSync(fd, frame(2, "")); closeSync(fd); }, Number(cancelAfter));
} else {
  // Keep the write end open until the worker exits; closing it early makes
  // the worker's cancel listener read EOF.
  setInterval(() => {}, 1 << 30);
}
