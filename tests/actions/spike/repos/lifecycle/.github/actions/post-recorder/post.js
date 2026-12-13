const fs = require('node:fs');
const path = require('node:path');

// Append rather than write so a repeated post phase leaves a second line.
const dir = path.join(process.env.GITHUB_WORKSPACE, 'evidence');
fs.mkdirSync(dir, { recursive: true });
const state = process.env.STATE_recorded ?? '';
fs.appendFileSync(path.join(dir, 'recorder-post'), `post state=${state}\n`);
