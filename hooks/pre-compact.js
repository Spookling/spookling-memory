#!/usr/bin/env node
// Claude Code PreCompact hook: POST stdin to the local server, print nothing (Claude Code drops PreCompact's systemMessage), exit 0.
if (process.env.SPOOKLING_TAGGING) process.exit(0); // a tagging call the server started
const local = require('./local.cjs'); // finds the server and checks it is ours: nothing is sent to another program
const pulse = require('./pulse.js');
const done = () => process.exit(0);
const chunks = [];
process.stdin.on('data', (c) => chunks.push(c));
process.stdin.on('error', done);
process.stdin.on('end', async () => {
  const input = Buffer.concat(chunks);
  let p = {};
  try { p = JSON.parse(input) || {}; } catch {}
  try {
    const r = await local.call({ folder: local.folderOf(p), route: '/v1/hook/pre-compact', body: input, replyMs: local.COMPACT_REPLY_MS });
    pulse.write(p, { event: 'compact', up: local.awake(r), ...(r.up && r.status === 200 && pulse.counts(r.pulse)) });
  } catch { /* still exits 0 */ }
  done();
});
