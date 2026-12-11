// The local memory server, for every caller (the hooks, the Codex hook, the CLI): found through its address file,
// asked with one stamped request, and believed only when its reply carries the server's stamp.
// The server writes ~/.spookling/servers/<id>.json at start (server/spookling_memory/address.py): its port, its pid and
// a secret only this user can read. Nothing here assumes a port: a program that merely holds 7447 is never spoken to.
// The file is the only way to the server: SPOOKLING_MEMORY_URL, which older versions read, is not read any more.
// Never throws. Any doubt (no file, a dead server, a reply without the stamp) is "no server": nothing sent, nothing believed.
'use strict';
const crypto = require('node:crypto');
const fs = require('node:fs');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const pulse = require('./pulse.js');

const WIN = process.platform === 'win32';
const HOST = '127.0.0.1';
const DEFAULT_PORT = 7447; // only to choose between several of the user's own servers, as before: never to find one
const NONCE = 'x-spookling-nonce', TIME = 'x-spookling-time', PROOF = 'x-spookling-proof', PULSE = 'x-spookling-pulse';
const CONNECT_MS = 1000; // the server must accept the connection within this: WSL drops a dead port instead of refusing it
const REPLY_MS = 15000; // once connected, the longest the server may take to answer (it may be recalling or tagging)
const COMPACT_REPLY_MS = 60000; // compaction rebuilds the survivor block, which can take a while
const SLOW_REPLY_MS = 600000; // the CLI's own calls (backfill, export, import): a long transcript or a large memory takes minutes
const BOOT_SLACK = 60; // seconds of clock drift allowed when asking "was this file written before the last boot?"

// The stamp recipe, as in server/spookling_memory/signing.py; cli/test/fixtures/stamp-vectors.json holds both to it.
const sha = (buf) => crypto.createHash('sha256').update(buf).digest('hex');
const stamp = (secret, parts) => crypto.createHmac('sha256', Buffer.from(secret, 'hex')).update(parts.join('\n'), 'utf8').digest('hex');
const requestProof = (secret, method, target, nonce, at, body) =>
  stamp(secret, ['spookling-request-v1', String(method).toUpperCase(), target, nonce, String(at), sha(body)]);
const replyProof = (secret, nonce, status, pulseHeader, body) =>
  stamp(secret, ['spookling-reply-v1', nonce, String(status), pulseHeader || '', sha(body)]);
const equal = (a, b) => {
  const x = Buffer.from(String(a), 'utf8'), y = Buffer.from(String(b), 'utf8');
  return x.length === y.length && crypto.timingSafeEqual(x, y);
};

// One spelling per folder, as address.py's real(): links and short names resolved, Windows' case folded.
const real = (folder) => { const p = fs.realpathSync.native(folder); return WIN ? p.toLowerCase() : p; };
const ident = (folder) => sha(Buffer.from(real(folder), 'utf8')).slice(0, 32);
const dataDir = (home = os.homedir()) => path.join(home, '.spookling');
const serversDir = (home) => path.join(dataDir(home), 'servers');
const addressFile = (folder, home) => path.join(serversDir(home), `${ident(folder)}.json`);

// ours alone to write (off Windows, where the user profile is private by its own rules)
const mine = (file) => {
  if (WIN) return true;
  const st = fs.statSync(file);
  return st.uid === process.getuid() && !(st.mode & 0o022);
};
// A file worth believing: ours alone to write, and whole.
function load(file) {
  try {
    if (!mine(file)) return null;
    const i = JSON.parse(fs.readFileSync(file, 'utf8'));
    const ok = i && i.v === 1 && Number.isInteger(i.port) && i.port > 0 && i.port < 65536 && Number.isInteger(i.pid) && i.pid > 0
      && typeof i.secret === 'string' && /^[0-9a-f]{64}$/.test(i.secret) && typeof i.folder === 'string';
    return ok ? i : null;
  } catch { return null; }
}
const running = (pid) => { try { process.kill(pid, 0); return true; } catch { return false; } };
// a reboot ends every server but leaves its file: one written (or last confirmed, `seen`) before this boot is stale
const sinceBoot = (i) => Math.max(Number(i.started) || 0, Number(i.seen) || 0) >= Date.now() / 1000 - os.uptime() - BOOT_SLACK;
const live = (i) => !!i && running(i.pid) && sinceBoot(i);
const sameDir = (a, b) => {
  try {
    const x = fs.statSync(a, { bigint: true }), y = fs.statSync(b, { bigint: true });
    return x.dev === y.dev && x.ino === y.ino;
  } catch { return false; }
};

// One server inside WSL can serve Claude Code on Windows too (cli/README.md). It keeps its address file in the WSL
// home, which Windows reaches over the \\wsl.localhost share: Windows `init` on a WSL clone records that home in
// ~/.spookling/wsl.json. A Linux pid and a Linux boot time cannot be checked from Windows. The server's heartbeat can:
// it confirms its file every BEAT_S (`seen`), so a file whose heartbeat has stopped was left behind (WSL shut down, a
// crash) and is not followed. That is judged by change, never by comparing the two systems' clocks (WSL's can fall
// behind Windows' after sleep): this side notes when, by its own clock, it first saw the value the file has now.
const BEAT_S = 60; // address.py's PERIOD_S; cli/test/local.test.js holds the two together
const QUIET_S = 2 * BEAT_S; // the same value for longer than this: the server looks gone
const GRACE_S = BEAT_S + 30; // ...but this machine may only have slept: the server gets one more beat's time, once
const awayFile = (home) => path.join(dataDir(home), 'wsl.json');
const beatsFile = (home) => path.join(dataDir(home), 'wsl-beats.json');
// what this side noted so far: { <address file's name>: { beat, since[, grace] } }; anything unreadable is "nothing noted"
function beatsNoted(home) {
  try {
    const file = beatsFile(home);
    if (!mine(file)) return {};
    const p = JSON.parse(fs.readFileSync(file, 'utf8'));
    return p && p.v === 1 && p.beats && typeof p.beats === 'object' && !Array.isArray(p.beats) ? p.beats : {};
  } catch { return {}; }
}
function noteBeats(home, beats) {
  const file = beatsFile(home), tmp = `${file}.${process.pid}.tmp`;
  try {
    fs.writeFileSync(tmp, JSON.stringify({ v: 1, beats }), { mode: 0o600 });
    fs.renameSync(tmp, file);
  } catch { try { fs.unlinkSync(tmp); } catch { /* never written */ } } // not noted: the next look counts from then
}
/** The servers inside WSL whose heartbeat has not stopped. `now`: this machine's clock, in seconds. A file seen for
 *  the first time, or with a new value, is live. One that keeps its value past QUIET_S gets GRACE_S more, once, then
 *  is left alone until its value changes. If the notes cannot be kept, a file is live while it is there, as before. */
function awayLive(home, away, now = Date.now() / 1000) {
  const dir = serversDir(away);
  let names;
  try { names = fs.readdirSync(dir).filter((f) => f.endsWith('.json')); } catch { return []; /* no such folder */ }
  const was = beatsNoted(home), next = {}, found = [];
  for (const name of names) {
    const i = load(path.join(dir, name));
    if (!i) continue;
    const beat = `${i.started}:${i.seen}`; // `seen` moves at each beat, `started` when the server starts again
    let b = was[name];
    const known = b && b.beat === beat && Number.isFinite(b.since) && (b.grace === undefined || Number.isFinite(b.grace));
    if (!known || now < (b.grace === undefined ? b.since : b.grace)) b = { beat, since: now }; // new, or this clock was set back
    else if (b.grace === undefined && now - b.since > QUIET_S) b = { beat, since: b.since, grace: now };
    next[name] = b;
    if (b.grace === undefined || now - b.grace <= GRACE_S) found.push(i);
  }
  if (JSON.stringify(next) !== JSON.stringify(was)) noteBeats(home, next);
  return found;
}
function awayHome(home) {
  try {
    const file = awayFile(home);
    if (!mine(file)) return null;
    const p = JSON.parse(fs.readFileSync(file, 'utf8'));
    return p && p.v === 1 && typeof p.home === 'string' && path.isAbsolute(p.home) ? p.home : null;
  } catch { return null; }
}
const listed = (dir, ok) => {
  try { return fs.readdirSync(dir).filter((f) => f.endsWith('.json')).map((f) => load(path.join(dir, f))).filter(ok); } catch { return []; /* no such folder */ }
};

/** The address of the server for this memory folder, else of the user's one running server (as when every project
 *  shared the server on the usual port), else null. Only live servers: a running pid and a file from this boot; for
 *  a server inside WSL, a file whose heartbeat has not stopped (awayLive). */
function find(folder, home, now) {
  try {
    const dir = serversDir(home);
    let own = null;
    if (folder) { try { own = load(addressFile(folder, home)); } catch { /* the folder is gone */ } }
    if (live(own)) return own;
    const away = awayHome(home);
    const all = listed(dir, live).concat(away ? awayLive(home, away, now) : []);
    const same = folder && all.find((i) => sameDir(i.folder, folder)); // the folder spelled another way
    if (same) return same;
    return all.length === 1 ? all[0] : all.find((i) => i.port === DEFAULT_PORT) || null;
  } catch { return null; }
}

/** One stamped request to the local memory server. Resolves, never rejects:
 *  { up: true, status, body (Buffer), text, pulse, port } when the reply carries the server's stamp;
 *  { up: false, why } otherwise: 'no-server' (no live address file: nothing was sent), 'no-answer' (nothing accepted
 *  the connection), 'no-reply' (connected, then silence, a broken reply, or one still coming after replyMs),
 *  'not-spookling' (a reply without the stamp: not believed). Always to 127.0.0.1, on the port the file names. */
function call({ folder, home, method = 'POST', route, body = '', type = 'application/json', replyMs = REPLY_MS } = {}) {
  return new Promise((resolve) => {
    let settled = false, deadline = null;
    const end = (r) => { if (!settled) { settled = true; clearTimeout(deadline); resolve(r); } };
    try {
      const info = find(folder, home);
      if (!info) return end({ up: false, why: 'no-server' });
      const payload = Buffer.isBuffer(body) ? body : Buffer.from(body || '', 'utf8');
      const nonce = crypto.randomBytes(16).toString('hex'), at = String(Math.floor(Date.now() / 1000));
      const headers = { [NONCE]: nonce, [TIME]: at, [PROOF]: requestProof(info.secret, method, route, nonce, at, payload), 'content-length': payload.length };
      if (method !== 'GET') headers['content-type'] = type;
      let connected = false;
      const req = http.request({ host: HOST, port: info.port, path: route, method, headers, timeout: CONNECT_MS }, (res) => {
        const chunks = [];
        res.on('data', (d) => chunks.push(d));
        res.on('error', () => end({ up: false, why: 'no-reply' }));
        res.on('end', () => {
          const buf = Buffer.concat(chunks);
          const counts = typeof res.headers[PULSE] === 'string' ? res.headers[PULSE] : '';
          if (!equal(res.headers[PROOF] || '', replyProof(info.secret, nonce, res.statusCode, counts, buf))) return end({ up: false, why: 'not-spookling' });
          end({ up: true, status: res.statusCode, body: buf, text: buf.toString('utf8'), pulse: counts, port: info.port });
        });
      });
      req.on('socket', (s) => s.once('connect', () => { connected = true; req.setTimeout(replyMs); }));
      // the socket timeout is for silence; this is for a reply that never ends: no caller is held past connect + reply time
      deadline = setTimeout(() => { end({ up: false, why: connected ? 'no-reply' : 'no-answer' }); req.destroy(); }, CONNECT_MS + replyMs);
      req.on('timeout', () => req.destroy());
      req.on('error', () => end({ up: false, why: connected ? 'no-reply' : 'no-answer' }));
      req.end(payload);
    } catch { end({ up: false, why: 'no-answer' }); }
  });
}

/** Is a server there? It answered, or it took the connection and is still working: what the status line calls awake. */
const awake = (r) => !!r && (r.up || r.why === 'no-reply');

/** The memory folder a hook with this stdin JSON means: the project's .memory, else ~/.memory (undefined when neither is there). */
const folderOf = (p) => pulse.folder(process.env.CLAUDE_PROJECT_DIR || (p && p.cwd));

module.exports = { call, find, awake, folderOf, addressFile, serversDir, awayFile, beatsFile, ident, requestProof, replyProof, NONCE, TIME, PROOF, PULSE, REPLY_MS, COMPACT_REPLY_MS, SLOW_REPLY_MS, BEAT_S, QUIET_S, GRACE_S };
