const fs = require('node:fs');
const path = require('node:path');

// Append rather than write so a repeated main phase leaves a second line.
const dir = path.join(process.env.GITHUB_WORKSPACE, 'evidence');
fs.mkdirSync(dir, { recursive: true });
fs.appendFileSync(path.join(dir, 'recorder-main'), 'main\n');
fs.appendFileSync(process.env.GITHUB_STATE, 'recorded=main\n');
