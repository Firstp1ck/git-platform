// Local test fixture (M5 item 29), not upstream code: writes state, then fails.
const fs = require("fs");
const path = require("path");
const dir = path.join(process.env.GITHUB_WORKSPACE, "probe");
const token = process.env.INPUT_TOKEN || "";
fs.mkdirSync(dir, { recursive: true });
fs.appendFileSync(path.join(dir, "launches"), "main\n");
fs.writeFileSync(path.join(dir, "main"), token + "\n");
fs.appendFileSync(process.env.GITHUB_STATE, "token=" + token + "\n");
process.exit(3);
