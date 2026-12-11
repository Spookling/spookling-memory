#!/usr/bin/env node
// Claude Code Stop hook: POST stdin to the local server, print nothing (Stop output could keep Claude going), exit 0.
// The private upload runs in a detached process: a down API is queued there and cannot hold this session.
if (process.env.SPOOKLING_TAGGING) process.exit(0); // a tagging call the server started
const local = require('./local.cjs'); // finds the server and checks it is ours: nothing is sent to another program
const pulse = require('./pulse.js');
let settled = false;
let p = {};
const done = () => {
  if (settled) return;
  settled = true;
  try {
    require('./upload-session.cjs').startUpload(p); // checks for a login itself
  } catch { /* missing on a partial copy: the local stop still exits 0 */ }
  process.exit(0);
};
const chunks = [];
process.stdin.on('data', (c) => chunks.push(c));
process.stdin.on('error', done);
process.stdin.on('end', async () => {
  const input = Buffer.concat(chunks);
  try { p = JSON.parse(input) || {}; } catch {}
  try {
    const r = await local.call({ folder: local.folderOf(p), route: '/v1/hook/stop', body: input });
    pulse.write(p, { event: 'stop', up: local.awake(r) });
  } catch { /* still exits 0 */ }
  done();
});
