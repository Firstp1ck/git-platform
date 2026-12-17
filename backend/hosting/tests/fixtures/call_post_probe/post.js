// Local test fixture (M5 item 29), not upstream code: appends once per launch, so a second
// launch leaves a second line.
const fs = require("fs");
const path = require("path");
const dir = path.join(process.env.GITHUB_WORKSPACE, "probe");
let main = "";
try {
  main = fs.readFileSync(path.join(dir, "main"), "utf8").trim();
} catch (err) {
  main = "missing:" + err.code;
}
fs.appendFileSync(path.join(dir, "launches"), "post\n");
fs.appendFileSync(path.join(dir, "post"), "state=" + (process.env.STATE_token || "") + " main=" + main + "\n");
