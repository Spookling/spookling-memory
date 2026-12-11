// spookling api | export | import | reset | check: the local memory server from the command line.
// They do what `curl http://127.0.0.1:7447/v1/...` did. That no longer works by itself: the server's port is whatever
// it got (its address file says which), and a server started with --require-signed takes only stamped requests. So
// these go through the hooks' own helper (hooks/local.cjs): the server is found through its address file, asked with
// one stamped request, and its reply is used only when it carries the server's stamp.
import { existsSync, readFileSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { homedir } from 'node:os';
import { join, resolve } from 'node:path';

const local = createRequire(import.meta.url)('../../hooks/local.cjs');

export const USAGE = {
  api: 'usage: spookling api <METHOD> <path> [<json> | -] [-o <file>]   for example: spookling api GET /v1/stats',
  export: 'usage: spookling export <file>',
  import: 'usage: spookling import <file>',
  reset: 'usage: spookling reset [--note "<why>"] [--yes] | spookling reset --undo',
  check: 'usage: spookling check   (it takes no options: marking a finding as seen is asked at a terminal, never skipped)',
};

// one line per reason hooks/local.cjs gives for "no server"; in none of them was a reply used
const WHY = {
  'no-server': 'No Spookling Memory server is running for this folder (a running one leaves an address file). Start it with spookling init, then run this again.',
  'no-answer': 'The memory server did not answer. It may have stopped without removing its address file: start it with spookling init, then run this again.',
  'no-reply': 'The memory server took the request and did not reply in time.',
  'not-spookling': 'What answered is not your Spookling Memory server: its reply did not carry the server\'s stamp, so nothing it said was used.',
};

/** The folder whose .memory a command means: this one when it has a .memory (or the home has none), else the home. */
export const memoryProject = (cwd, home) => (existsSync(join(cwd, '.memory')) || !existsSync(join(home, '.memory')) ? cwd : home);

const good = (r) => r.status >= 200 && r.status < 300;
const isText = (buf) => !buf.includes(0) && Buffer.from(buf.toString('utf8'), 'utf8').equals(buf);
const clip = (t, n = 120) => (t.length > n ? `${t.slice(0, n - 1)}…` : t);
const saidYes = (answer) => /^y(es)?$/i.test(String(answer).trim());
const SHOWN = 20; // how many unseen findings `check` prints: the latest ones
// under `check`'s findings when the server sends no explanation of its own (one older than integrity.explain)
const NO_EXPLANATION = 'Each line above is what the memory server\'s checks found in the memory\'s two records, log.jsonl and judgements.jsonl; .memory/server.log has the details.';
// the server's refusals are {"detail": "..."}; anything else is shown as it came
const detail = (r) => {
  try { const d = JSON.parse(r.text)?.detail; if (typeof d === 'string') return d; } catch { /* not JSON */ }
  return clip(r.text, 300);
};

// --name <value> or --name=<value> (also the short form, when given), taken out of the words; the rest stay in order
function take(words, name, short, fail) {
  const rest = [];
  let value;
  for (let i = 0; i < words.length; i++) {
    const w = words[i];
    if (w === `--${name}` || (short && w === short)) { value = words[++i]; if (value === undefined || value.startsWith('--')) fail(); }
    else if (w.startsWith(`--${name}=`)) { value = w.slice(name.length + 3); if (!value) fail(); }
    else rest.push(w);
  }
  return { rest, value };
}

const taken = (file) => `${file} already exists: pick another name, or remove it first.\n`;
// An archive holds the whole memory: readable by the user only, and never written over another file.
function save(file, bytes, error) {
  try {
    writeFileSync(file, bytes, { mode: 0o600, flag: 'wx' });
    return true;
  } catch (e) {
    error(e.code === 'EEXIST' ? taken(file) : `could not write ${file}: ${e.code || e.message}\n`);
    return false;
  }
}

/**
 * Runs one of the five commands; resolves the exit code. args: the command and its words.
 * io: { cwd, home, usage (throws the CLI's usage error), readStdin, ask, tty, write, error, call (hooks/local.cjs's, or a test's) }.
 */
export async function localCommand(cmd, args, io = {}) {
  const { cwd = process.cwd(), home = homedir(), usage, call = local.call } = io;
  const write = io.write || ((s) => process.stdout.write(s)), error = io.error || ((s) => process.stderr.write(s));
  const where = { folder: join(memoryProject(cwd, home), '.memory'), home };
  const send = (method, route, body, type) => call({ ...where, method, route, ...(body !== undefined && { body }), ...(type && { type }), replyMs: local.SLOW_REPLY_MS });
  const down = (r) => { error(`${WHY[r.why] || WHY['no-answer']}\n`); return 1; };
  const refused = (r) => { error(`The memory server answered ${r.status}: ${detail(r)}\n`); return 1; };
  const words = args.slice(1);

  if (cmd === 'api') {
    const { rest, value: out } = take(words, 'output', '-o', () => usage(USAGE.api));
    const [method, route, data, ...extra] = rest;
    if (!method || !route || extra.length || !/^[A-Za-z]+$/.test(method) || !route.startsWith('/')) usage(USAGE.api);
    const file = out === undefined ? null : resolve(cwd, out);
    if (file && existsSync(file)) { error(taken(file)); return 1; }
    let body;
    if (data !== undefined) {
      body = data === '-' ? await io.readStdin() : data;
      try { JSON.parse(body); } catch {
        usage(`the body is not JSON: ${clip(body) || '(empty)'}\nPowerShell can drop the quotes inside an argument. Pipe the JSON instead:  '{"note":"x"}' | spookling api POST /v1/reset -`);
      }
    }
    const r = await send(method.toUpperCase(), route, body);
    if (!r.up) return down(r);
    if (!good(r)) error(`HTTP ${r.status}\n`);
    if (file && good(r)) {
      if (!save(file, r.body, error)) return 1;
      write(`saved ${r.body.length} bytes to ${file}\n`);
      return 0;
    }
    if (!isText(r.body)) { error(`The reply is ${r.body.length} bytes that are not text: add -o <file> to save it.\n`); return 1; }
    if (r.text) write(r.text.endsWith('\n') ? r.text : `${r.text}\n`);
    return good(r) ? 0 : 1;
  }

  if (cmd === 'export') {
    if (words.length !== 1 || words[0].startsWith('-')) usage(USAGE.export);
    const file = resolve(cwd, words[0]);
    if (existsSync(file)) { error(taken(file)); return 1; }
    const r = await send('GET', '/v1/export');
    if (!r.up) return down(r);
    if (!good(r)) return refused(r);
    if (!save(file, r.body, error)) return 1;
    write(`Saved the memory to ${file} (${r.body.length} bytes). It holds every turn: keep it private.\n`);
    return 0;
  }

  if (cmd === 'import') {
    if (words.length !== 1 || words[0].startsWith('-')) usage(USAGE.import);
    let bytes;
    try { bytes = readFileSync(resolve(cwd, words[0])); } catch (e) { error(`could not read ${words[0]}: ${e.code || e.message}\n`); return 1; }
    const r = await send('POST', '/v1/import', bytes, 'application/octet-stream');
    if (!r.up) return down(r);
    if (!good(r)) return refused(r);
    let n = {};
    try { n = JSON.parse(r.text) || {}; } catch { /* a reply we cannot count from: say so below */ }
    write(`Restored ${words[0]}: ${n.events ?? '?'} turns, ${n.judgements ?? '?'} judgements.\n`);
    if (typeof n.note === 'string' && n.note) write(`${n.note}\n`); // what the server could not hold against a seal
    return 0;
  }

  if (cmd === 'reset') {
    const { rest, value: note } = take(words, 'note', null, () => usage(USAGE.reset));
    const undo = rest.includes('--undo'), yes = rest.includes('--yes');
    if (rest.some((w) => w !== '--undo' && w !== '--yes') || (undo && note !== undefined)) usage(USAGE.reset);
    if (undo) {
      const r = await send('POST', '/v1/reset/undo', '{}');
      if (!r.up) return down(r);
      if (!good(r)) return refused(r);
      write('The last reset is undone: everything from before it is back.\n');
      return 0;
    }
    if (!yes) {
      if (!io.tty) usage('spookling reset asks for confirmation and this is not a terminal. Add --yes to reset without asking.');
      write('This starts the memory fresh from now: facts in force are closed, earlier turns are shown only for questions about\n'
        + 'before the reset, and earlier rules are no longer pinned. Nothing is deleted: spookling reset --undo brings it all back.\n');
      if (!saidYes(await io.ask('Reset? [y/N] '))) { write('Nothing reset.\n'); return 0; }
    }
    const r = await send('POST', '/v1/reset', JSON.stringify({ note: note ?? '' }));
    if (!r.up) return down(r);
    if (!good(r)) return refused(r);
    write('Reset. spookling reset --undo reverses it.\n');
    return 0;
  }
  // What the server's checks found in the two records and the user has not marked as seen yet (integrity.py). The
  // server words each finding, what they mean together (integrity.explain) and why its slip could not be written
  // (integrity.slip_error); this prints them and asks, and says nothing of its own about what was found. Exit 0:
  // nothing waits (or it was just marked); 1: it still does.
  if (cmd === 'check') {
    if (words.length) usage(USAGE.check); // no --yes: only a person at a terminal says they have looked
    const r = await send('GET', '/v1/stats');
    if (!r.up) return down(r);
    if (!good(r)) return refused(r);
    let said;
    try { said = JSON.parse(r.text); } catch { /* a reply we cannot read: said below */ }
    // serve --no-seals: nothing is looked for and there is no seal to mark with, so nothing can wait: exit 0, as for
    // "nothing waits". The words say seals are off; a program that must know reads no_seals in /v1/stats
    if (said?.no_seals === true) {
      write('Seals are off on this memory server (--no-seals): log.jsonl and judgements.jsonl are not checked, and nothing can be marked as seen.\n'
        + 'Run spookling init --seals to turn them back on.\n');
      return 0;
    }
    const unseen = said?.integrity?.unseen;
    if (!Array.isArray(unseen)) { error('The memory server did not say what its checks found: it is older than this command. Restart it with spookling init --update.\n'); return 1; }
    // found and not in a seal yet (the server could not write one, or the memory is empty): shown, and not to be marked
    const waiting = Array.isArray(said.integrity.waiting) ? said.integrity.waiting : [];
    const n = unseen.length + waiting.length;
    // not "no change was found": findings marked as seen earlier are not listed here. A server that could not write
    // its slip says so (integrity.slip_error): its finding comes back at every start, also after it was marked. With
    // findings to show, the server's explanation below ends with the same words
    const slip = said.integrity.slip_error;
    if (!n) { write(`Nothing is waiting to be seen.\n${typeof slip === 'string' && slip ? `${slip}\n` : ''}`); return 0; }
    write(`The memory server's checks found ${n === 1 ? 'this' : `these ${n} things`}:\n`);
    // the latest SHOWN only: one line typed into judgements.jsonl can list hundreds, and they must not flood the terminal
    const earlier = Math.max(0, unseen.length - SHOWN);
    if (earlier) write(`  ${earlier} earlier one${earlier === 1 ? ' is' : 's are'} not shown: spookling api GET /v1/stats lists every one\n`);
    for (const f of [...unseen.slice(earlier), ...waiting]) write(`  ${f?.at ? `${f.at}  ` : ''}${String(f?.says ?? 'a finding this command cannot read')}\n`);
    // what they mean is the server's to say: it knows a moved folder from a changed record. A server that sends no
    // explanation gets a sentence that claims nothing
    const explain = said.integrity.explain;
    write(`${typeof explain === 'string' && explain ? explain : NO_EXPLANATION}\n`);
    if (waiting.length) { write('Nothing was marked: not every finding is in the records yet. Run spookling check again later.\n'); return 1; }
    if (!io.tty) { write('Nothing was marked: run spookling check in a terminal to mark this as seen.\n'); return 1; }
    if (!saidYes(await io.ask('Mark as seen? [y/N] '))) { write('Left as it is: the warning under your prompts stays.\n'); return 1; }
    const m = await send('POST', '/v1/integrity/seen', JSON.stringify({ upto: String(unseen.at(-1)?.seal ?? '') }));
    if (!m.up) return down(m);
    if (!good(m)) return refused(m);
    write('Marked as seen: the warning under your prompts stops. What was found stays in the records.\n');
    return 0;
  }
  return usage(`unknown command: ${cmd}`);
}
