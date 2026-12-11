#!/usr/bin/env node
// Claude Code UserPromptSubmit hook: POST stdin to the local server, print its reply, exit 0.
// The server is found and checked by local.cjs: only a reply that carries its stamp is printed.
if (process.env.SPOOKLING_TAGGING) process.exit(0); // a tagging call the server started
const local = require('./local.cjs');
const pulse = require('./pulse.js');
const done = () => process.exit(0);
// Logged in: tell the model which session this is, so "share this chat" can name it. The id and nothing else. Never throws; nothing when logged out.
const sessionLine = (p) => {
  try {
    const up = require('./upload-session.cjs');
    if (!up.hasToken() || typeof p.session_id !== 'string' || !p.session_id) return '';
    return `Spookling session: ${p.session_id}`; // the id only: the tools are not advertised on every prompt
  } catch { return ''; }
};
let rulesBlock = ''; // the cloud's project rules when its memory answer was unavailable: they go first, before any local recall
const withSession = (body, p) => {
  const line = sessionLine(p);
  if (!line && !rulesBlock) return body;
  try {
    const o = body ? JSON.parse(body) : {};
    const h = o.hookSpecificOutput || { hookEventName: 'UserPromptSubmit' };
    h.additionalContext = [rulesBlock, h.additionalContext, line].filter(Boolean).join('\n');
    return JSON.stringify({ ...o, hookSpecificOutput: h });
  } catch { return body; }
};
// No recall to print (the server is down or answered nothing): still tell the model which session this is, when logged in.
const emitOnlySession = (p) => {
  const only = withSession('', p);
  return only ? process.stdout.write(only, done) : done();
};
const chunks = [];
process.stdin.on('data', (c) => chunks.push(c));
process.stdin.on('error', done);
// Cloud mode: ask the Spookling cloud first (a hard ~1.8 s budget inside). null means fall through to the local server below.
const emitCloud = (p, r) => {
  pulse.write(p, { event: 'prompt', up: true, chats: r.items.length, cloud: true });
  if (!r.context) return emitOnlySession(p);
  const body = JSON.stringify({ hookSpecificOutput: { hookEventName: 'UserPromptSubmit', additionalContext: r.context },
    systemMessage: `👻 ${r.items.length || 'some'} ${r.items.length === 1 ? 'item' : 'items'} from your cloud memory` });
  process.stdout.write(withSession(body, p), done);
};
process.stdin.on('end', async () => {
  const input = Buffer.concat(chunks);
  let p = {};
  try { p = JSON.parse(input) || {}; } catch {}
  try {
    const r = typeof p.prompt === 'string' && await require('./cloud.cjs').retrieve(p);
    if (r && r.rulesOnly) rulesBlock = r.context;
    else if (r) return emitCloud(p, r);
  } catch { /* the local path below */ }
  try {
    const r = await local.call({ folder: local.folderOf(p), route: '/v1/hook/user-prompt-submit', body: input });
    if (!r.up || r.status !== 200 || !r.text) {
      pulse.write(p, { event: 'prompt', up: local.awake(r) });
      return emitOnlySession(p);
    }
    // alert: the server's word for the user, not a count: its address file was touched (address.py, Watch), or the
    // records were changed outside the server and not yet marked as seen (integrity.notice)
    const { alert, ...c } = pulse.counts(r.pulse);
    pulse.write(p, { event: 'prompt', up: true, ...c });
    let body = r.text;
    // a transcript line only for recall about this prompt: standing rules alone come with every prompt
    const lines = [(c.facts || c.events || c.chats) && `👻 ${pulse.said(c)} from memory`, typeof alert === 'string' && alert && `⚠ ${alert}`].filter(Boolean);
    if (lines.length) {
      try { body = JSON.stringify({ ...JSON.parse(body), systemMessage: lines.join('\n') }); } catch {}
    }
    process.stdout.write(withSession(body, p), done); // exit only once stdout has flushed
  } catch { done(); }
});
