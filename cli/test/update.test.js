import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { chmodSync, existsSync, mkdirSync, readFileSync, realpathSync, statSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, parse } from 'node:path';
import { fileURLToPath } from 'node:url';
import { memoryServer, tmpHome } from './helpers.mjs';
import { compareVersions, cachedNotice, isSemver, latestVersion, updateAvailable } from '../src/registry.js';
import { update } from '../src/update.js';
import { main } from '../src/main.js';
import { whoami } from '../src/account.js';
import { SWITCHES, TAGGERS, VERSION, detectInstall, noFlag, portListener, serveArgs, serverVersion, status, stopOldServers, switchChoice } from '../src/wizard.js';
import {
  addHooks, addMcp, addStatusLine, claudeDesktopConfigPath, codexHandlers, codexHooksPath, hookHandlers, mcpEntry, mcpPath, settingsPath,
} from '../src/hooks.js';

const BIN = fileURLToPath(new URL('../../bin/spookling-memory.js', import.meta.url));
const tmp = (p = 'spk-up-') => tmpHome(p);
const collect = () => { const lines = []; return { lines, write: (s) => lines.push(s) }; };
const text = (c) => c.lines.join('');

// ---- versions and the registry

test('semver: parsed, ordered, pre-releases before releases', () => {
  assert.equal(isSemver('0.2.1'), true);
  for (const bad of ['', '1.2', 'v1.2.3', '1.2.3.4', 'latest', '1.2.x', undefined]) assert.equal(isSemver(bad), false, String(bad));
  assert.equal(compareVersions('0.2.1', '0.2.0'), 1);
  assert.equal(compareVersions('0.2.0', '0.10.0'), -1);
  assert.equal(compareVersions('1.0.0', '1.0.0'), 0);
  assert.equal(compareVersions('1.0.0-rc.1', '1.0.0'), -1);
  assert.equal(compareVersions('1.0.0-rc.2', '1.0.0-rc.10'), -1);
});

const registry = (version, { status = 200 } = {}) => async (url) => {
  assert.equal(String(url), 'https://registry.npmjs.org/spookling/latest');
  return new Response(JSON.stringify({ version }), { status });
};

test('latestVersion: fetch first, npm view as the fallback, the reason when both fail', async () => {
  assert.equal(await latestVersion({ fetchImpl: registry('0.2.1') }), '0.2.1');
  const offline = async () => { throw Object.assign(new TypeError('fetch failed'), { cause: { code: 'ENOTFOUND' } }); };
  const npm = (stdout, status = 0) => () => ({ status, stdout });
  assert.equal(await latestVersion({ fetchImpl: offline, run: npm('"0.3.0"\n') }), '0.3.0');
  await assert.rejects(latestVersion({ fetchImpl: offline, run: npm('', 1) }), /ENOTFOUND/);
  await assert.rejects(latestVersion({ fetchImpl: registry('0.2.1', { status: 503 }), run: npm('', 1) }), /registry answered 503/);
});

// ---- spookling update

const base = (extra = {}) => {
  const c = collect(), calls = [];
  return {
    c, calls,
    opts: {
      home: tmp(), cwd: tmp(), current: '0.2.0', write: c.write,
      lookup: async () => '0.2.0',
      run: (cmd, args, o) => { calls.push({ cmd, args, o }); return { status: 0 }; },
      isStale: () => false, wiredAt: () => [], detect: async () => ({ targets: [{}] }), reinit: async () => 0,
      ...extra,
    },
  };
};

test('update: up to date', async () => {
  const { c, calls, opts } = base();
  assert.equal(await update(opts), 0);
  assert.equal(text(c), 'spookling 0.2.0 is the latest.\n');
  assert.deepEqual(calls, []);
});

test('update: a newer version runs that version\'s init --update through npx', async () => {
  const { c, calls, opts } = base({ lookup: async () => '0.2.1' });
  assert.equal(await update(opts), 0);
  assert.equal(text(c), 'Updating spookling 0.2.0 → 0.2.1…\nRestart open Claude Code / Codex sessions to load the new version.\n');
  assert.equal(calls.length, 1);
  assert.equal(calls[0].cmd, 'npx');
  assert.deepEqual(calls[0].args, ['--yes', 'spookling@0.2.1', 'init', '--update']);
  assert.equal(calls[0].o.cwd, opts.cwd);
  assert.equal(calls[0].o.stdio, 'inherit');
});

test('update --check: 0 when current, 10 when an update is available, nothing is run', async () => {
  let r = base({ check: true });
  assert.equal(await update(r.opts), 0);
  assert.match(text(r.c), /spookling 0\.2\.0 is the latest\./);
  r = base({ check: true, lookup: async () => '0.2.1' });
  assert.equal(await update(r.opts), 10);
  assert.match(text(r.c), /spookling 0\.2\.1 is available \(you have 0\.2\.0\)\. Run spookling update\./);
  assert.deepEqual(r.calls, []);
});

test('update: offline says so and exits 1', async () => {
  const { c, opts } = base({ lookup: async () => { throw new Error('ENOTFOUND'); } });
  assert.equal(await update(opts), 1);
  assert.equal(text(c), "Couldn't check for updates (ENOTFOUND). Try again later, or run npx spookling@latest init.\n");
});

test('update: no npx, or an init that fails, prints the manual command and exits 1', async () => {
  let r = base({ lookup: async () => '0.2.1', run: () => ({ error: Object.assign(new Error('x'), { code: 'ENOENT' }), status: null }) });
  assert.equal(await update(r.opts), 1);
  assert.match(text(r.c), /npx is not on your PATH\. Run this yourself: npx --yes spookling@0\.2\.1 init --update/);
  r = base({ lookup: async () => '0.2.1', run: () => ({ status: 3 }) });
  assert.equal(await update(r.opts), 1);
  assert.match(text(r.c), /did not finish \(npx exited 3\)\. Run npx spookling@latest init by hand\./);
  assert.doesNotMatch(text(r.c), /Restart/);
});

test('update --version: validated as semver; a downgrade needs --force', async () => {
  let r = base({ version: 'banana' });
  assert.equal(await update(r.opts), 2);
  assert.match(text(r.c), /--version takes a version like 1\.2\.3/);
  r = base({ version: '1.2' });
  assert.equal(await update(r.opts), 2);
  r = base({ version: '0.1.3', current: '0.2.0' });
  assert.equal(await update(r.opts), 1);
  assert.match(text(r.c), /Refusing to go from 0\.2\.0 to 0\.1\.3\. Add --force/);
  assert.deepEqual(r.calls, []);
  r = base({ version: '0.1.3', current: '0.2.0', force: true });
  assert.equal(await update(r.opts), 0);
  assert.deepEqual(r.calls[0].args, ['--yes', 'spookling@0.1.3', 'init', '--update']);
  r = base({ version: '0.3.0' });
  assert.equal(await update(r.opts), 0);
  assert.deepEqual(r.calls[0].args, ['--yes', 'spookling@0.3.0', 'init', '--update']);
});

test('update on the latest version still re-wires when the hooks use an older folder', async () => {
  const seen = [];
  let r = base({ isStale: () => true, wiredAt: () => ['0.1.9', '0.2.0'], reinit: async (o) => { seen.push(o.project); return 0; } });
  assert.equal(await update(r.opts), 0);
  assert.match(text(r.c), /is the latest\.\nYour hooks, MCP entries or launcher still point at 0\.1\.9; re-wiring them to 0\.2\.0\./);
  assert.deepEqual(seen, [r.opts.cwd]);
  assert.deepEqual(r.calls, []);
  seen.length = 0;
  r = base({ isStale: () => false, reinit: async (o) => { seen.push(o); return 0; } });
  await update(r.opts);
  assert.deepEqual(seen, []);
});

test('main routes update and init --update, and the help lists update', async () => {
  const got = [];
  const out = [];
  const w = process.stdout.write;
  process.stdout.write = (s) => { out.push(String(s)); return true; };
  const deps = { home: '/h', cwd: '/c', exit: () => {}, update: async (o) => { got.push(o); return 0; }, initUpdate: async (o) => { got.push({ init: o }); return 0; } };
  try {
    await main(['node', 's', 'update'], deps);
    await main(['node', 's', 'update', '--check'], deps);
    await main(['node', 's', 'update', '--version', '0.1.3', '--force'], deps);
    await main(['node', 's', 'init', '--update'], deps);
    assert.equal(await main(['node', 's', 'update', '--version'], deps), 2);
    await main(['node', 's', 'help'], deps);
  } finally { process.stdout.write = w; }
  assert.deepEqual(got.map((o) => o.init ? ['init', o.init.project] : [o.check, o.version, o.force]), [[false, undefined, false], [true, undefined, false], [false, '0.1.3', true], ['init', '/c']]);
  assert.match(out.join(''), /spookling update \[--check\] \[--version x \[--force\]\]/);
});

// ---- the daily notice

test('the update notice is cached for 24 h, skipped by SPOOKLING_NO_UPDATE_CHECK and CI', async () => {
  const home = tmp();
  let asked = 0, t = 1_000_000;
  const fetchImpl = async (u) => { asked += 1; return registry('0.2.1')(u); };
  const args = (env = {}) => ({ home, current: '0.2.0', env, fetchImpl, now: () => t });
  assert.equal(await updateAvailable(args()), '0.2.1');
  assert.equal(await updateAvailable(args()), '0.2.1');
  assert.equal(asked, 1, 'the second call is answered from update-check.json');
  assert.equal(statSync(join(home, '.spookling', 'update-check.json')).mode & 0o777, process.platform === 'win32' ? statSync(join(home, '.spookling', 'update-check.json')).mode & 0o777 : 0o600);
  t += 23 * 3600_000;
  await updateAvailable(args());
  assert.equal(asked, 1, 'still inside 24 h');
  t += 2 * 3600_000;
  await updateAvailable(args());
  assert.equal(asked, 2, 'after 24 h it asks again');
  const fresh = tmp();
  assert.equal(await updateAvailable({ ...args({ SPOOKLING_NO_UPDATE_CHECK: '1' }), home: fresh }), null);
  assert.equal(await updateAvailable({ ...args({ CI: 'true' }), home: fresh }), null);
  assert.equal(asked, 2);
  assert.equal(existsSync(join(fresh, '.spookling', 'update-check.json')), false);
  assert.equal(await updateAvailable({ ...args(), current: '0.2.1' }), null, 'nothing newer than what you run');
});

test('a failed check is remembered for the day and never throws', async () => {
  const home = tmp();
  let asked = 0;
  const fetchImpl = async () => { asked += 1; throw new TypeError('offline'); };
  const a = { home, current: '0.2.0', env: {}, fetchImpl, run: () => ({ status: 1 }), now: () => 5 };
  assert.equal(await updateAvailable(a), null);
  assert.equal(await updateAvailable(a), null);
  assert.equal(asked, 1);
});

test('status prints the update line; whoami prints it at most once a day, from the cache', async () => {
  const home = tmp();
  const said = [];
  const w = process.stdout.write;
  process.stdout.write = (s) => { said.push(String(s)); return true; };
  try { await status(home, async () => null, home, { update: { env: {}, fetchImpl: registry('9.9.9') } }); } finally { process.stdout.write = w; }
  assert.match(said.join('').replace(/\x1b\[[0-9;]*m/g, ''), /! update   9\.9\.9 is available\. Run spookling update\./);
  // the cache is now warm; whoami reads it and shows the line once
  const t = Date.now();
  assert.equal(cachedNotice({ home, current: VERSION, env: {}, now: () => t }), '9.9.9');
  assert.equal(cachedNotice({ home, current: '0.2.0', env: {}, now: () => t + 3600_000 }), null, 'not again within a day');
  assert.equal(cachedNotice({ home, current: '0.2.0', env: {}, now: () => t + 25 * 3600_000 }), '9.9.9');
  assert.equal(cachedNotice({ home, current: '0.2.0', env: { SPOOKLING_NO_UPDATE_CHECK: '1' }, now: () => t + 99 * 3600_000 }), null);
  void whoami;
});

test('status: the upgrade line points at spookling update, or npx for a wiring from before 0.2.0', async () => {
  const src = readFileSync(fileURLToPath(new URL('../src/wizard.js', import.meta.url)), 'utf8');
  assert.match(src, /'Run spookling update'/);
  assert.match(src, /'Run npx spookling@latest init'/);
  assert.doesNotMatch(src, /Run npx spookling init to finish upgrading/);
});

// ---- stopping the old server: only when it is ours

test('an old server is stopped only when its command line says it is ours, and then restarted where it ran', async () => {
  const home = tmp();
  const project = join(home, 'work');
  mkdirSync(join(project, '.memory'), { recursive: true });
  const ours = (v) => `uv run --project ${home}/.spookling-memory/${v}/server spookling-memory serve --folder .memory --port 7447`;
  assert.equal(serverVersion(ours('0.1.3')), '0.1.3');
  assert.equal(serverVersion('node /tmp/other.js serve'), null);
  const run = async (command) => {
    writeFileSync(join(project, '.memory', 'server.pid'), `${process.pid}\n`);
    const stopped = [];
    const ctx = { project, problems: [], skipped: [], written: [], say: async () => {}, auto: {
      home, ps: () => command, stop: (pid) => { stopped.push(pid); return true; }, alive: () => false, pause: async () => {},
      listener: () => null,
    } };
    await stopOldServers(ctx);
    return { stopped, ctx };
  };
  let r = await run(ours('0.1.3'));
  assert.deepEqual(r.stopped, [process.pid]);
  assert.equal(r.ctx.serverHome, project);
  assert.equal(r.ctx.auto.start, true);
  assert.equal(existsSync(join(project, '.memory', 'server.pid')), false);
  r = await run('/usr/bin/python3 -m http.server 7447');
  assert.deepEqual(r.stopped, [], 'not ours: left alone');
  assert.equal(existsSync(join(project, '.memory', 'server.pid')), true);
  r = await run(null);
  assert.deepEqual(r.stopped, [], 'a command line we could not read is not ours');
  r = await run(ours(VERSION));
  assert.deepEqual(r.stopped, [], 'the current version keeps running');
});

test('an old server with no pid file, or a stale one, is found by its port and restarted in its own folder', async () => {
  const home = tmp();
  const project = join(home, 'work');
  mkdirSync(join(project, '.memory'), { recursive: true });
  const ours = (v) => `${home}/.spookling-memory/${v}/server/.venv/bin/python3 ${home}/.spookling-memory/${v}/server/.venv/bin/spookling-memory serve --folder .memory --port 7447`;
  const run = async ({ command, cwd = home, stalePid = false }) => {
    if (stalePid) writeFileSync(join(home, '.memory', 'server.pid'), '999999\n');
    const stopped = [], dead = new Set();
    const ctx = { project, problems: [], skipped: [], written: [], say: async () => {}, auto: {
      home, ps: () => command, cwd: () => cwd, listener: () => 4242,
      stop: (pid) => { stopped.push(pid); dead.add(pid); return true; }, alive: (pid) => !dead.has(pid), pause: async () => {},
    } };
    await stopOldServers(ctx);
    return { stopped, ctx };
  };
  mkdirSync(join(home, '.memory'), { recursive: true });
  let r = await run({ command: ours('0.2.0'), stalePid: true });
  assert.deepEqual(r.stopped, [4242], 'the 0.2.0 server on the port is stopped though its pid file is stale');
  assert.equal(r.ctx.serverHome, home, 'restarted in the folder it ran from, where its .memory is');
  assert.equal(r.ctx.auto.start, true);
  assert.equal(existsSync(join(home, '.memory', 'server.pid')), false, 'the stale pid file is removed');
  r = await run({ command: ours(VERSION) });
  assert.deepEqual(r.stopped, [], 'the current version keeps running');
  r = await run({ command: '/usr/bin/python3 -m http.server 7447' });
  assert.deepEqual(r.stopped, [], 'not ours: left alone');
  r = await run({ command: ours('0.2.0'), cwd: null });
  assert.deepEqual(r.stopped, [], 'without its folder, a restart would open the wrong memory: not stopped');
  assert.match(r.ctx.problems.join(' '), /stop pid 4242, then run spookling update again/);
});

// ---- detecting what is wired, and what was chosen

// user-scope files live under the real home unless HOME points elsewhere. These tests write wiring, so every path is checked first:
// nothing outside the temp folder is ever written, and HOME is pointed at the temp home while detection reads it.
const TMP = realpathSync(tmpdir());
function guard(path) {
  if (!path.startsWith(TMP) && !path.startsWith(tmpdir())) throw new Error(`test would write outside the temp folder: ${path}`);
  return path;
}
function atHome(home, fn) {
  const keep = { HOME: process.env.HOME, USERPROFILE: process.env.USERPROFILE, HOMEDRIVE: process.env.HOMEDRIVE, HOMEPATH: process.env.HOMEPATH, CLAUDE_CONFIG_DIR: process.env.CLAUDE_CONFIG_DIR, CODEX_HOME: process.env.CODEX_HOME, XDG_CONFIG_HOME: process.env.XDG_CONFIG_HOME };
  // os.homedir() reads HOME on POSIX and USERPROFILE on Windows (Python's Path.home() also tries HOMEDRIVE+HOMEPATH)
  process.env.HOME = home;
  process.env.USERPROFILE = home;
  process.env.HOMEDRIVE = parse(home).root.replace(/[\\/]$/, '');
  process.env.HOMEPATH = home.slice(parse(home).root.length - 1);
  delete process.env.CLAUDE_CONFIG_DIR;
  delete process.env.CODEX_HOME;
  process.env.XDG_CONFIG_HOME = join(home, '.config');
  const done = () => { for (const [k, v] of Object.entries(keep)) { if (v === undefined) delete process.env[k]; else process.env[k] = v; } };
  try { const r = fn(); if (r?.then) return r.finally(done); done(); return r; } catch (e) { done(); throw e; }
}
function put(path, body) {
  guard(path);
  mkdirSync(join(path, '..'), { recursive: true });
  writeFileSync(path, body);
}
function wireClaude(home, project, scope, { ghost = true, version = '0.1.3' } = {}) {
  return atHome(home, () => {
    const dir = join(home, '.spookling-memory', version, 'hooks');
    let s = addHooks({}, hookHandlers(dir));
    if (ghost) s = addStatusLine(s, dir);
    const where = scope === 'user' ? home : project;
    put(settingsPath(where, scope), JSON.stringify(s, null, 2));
    put(mcpPath(where, scope), JSON.stringify(addMcp({}, mcpEntry(join(home, '.spookling-memory', version, 'server'), join(where, '.memory'))), null, 2));
  });
}
function wireCodex(home, project, scope, version = '0.1.3') {
  return atHome(home, () => {
    put(codexHooksPath(scope === 'user' ? home : project, scope), JSON.stringify(addHooks({}, codexHandlers(join(home, '.spookling-memory', version, 'hooks')))));
  });
}
const noServer = async () => null;

test('detect: Claude Code, user scope, ghost on', async () => {
  const home = tmp(), project = tmp();
  wireClaude(home, project, 'user');
  const d = await atHome(home, () => detectInstall({ project, home, probe: noServer }));
  assert.deepEqual(d.targets.map((t) => [t.harness, t.scope, t.ghost, t.tagger, t.start]), [['claude', 'user', true, 0, false]]);
});

test('detect: Claude Code in the project plus Codex for the user; the project is reported only when this folder is wired', async () => {
  const home = tmp(), project = tmp(), other = tmp();
  wireClaude(home, project, 'project', { ghost: false });
  wireCodex(home, project, 'user');
  mkdirSync(join(project, '.memory'), { recursive: true });
  writeFileSync(join(project, '.memory', 'keys.env'), 'ANTHROPIC_API_KEY=sk-ant-x\n');
  let d = await atHome(home, () => detectInstall({ project, home, probe: noServer }));
  assert.deepEqual(d.targets.map((t) => [t.harness, t.scope, t.ghost, t.tagger]).sort(), [['claude', 'project', false, 1], ['codex', 'user', null, 1]]);
  d = await atHome(home, () => detectInstall({ project: other, home, probe: noServer }));
  assert.deepEqual(d.targets.map((t) => [t.harness, t.scope]), [['codex', 'user']], 'no project-scope install in this folder');
});

test('detect: the running server\'s tagger and install.json win over guesses', async () => {
  const home = tmp(), project = tmp();
  wireClaude(home, project, 'user', { ghost: true });
  const live = async () => ({ tagger: { model: TAGGERS[2].model, via: 'codex' } });
  assert.equal((await atHome(home, () => detectInstall({ project, home, probe: live }))).targets[0].tagger, 2);
  mkdirSync(join(home, '.spookling'), { recursive: true });
  writeFileSync(join(home, '.spookling', 'install.json'), JSON.stringify({ installs: [
    { harness: 'claude', scope: 'user', project: null, ghost: false, tagger: 1, start: false },
    { harness: 'claude', scope: 'project', project: join(home, 'elsewhere'), ghost: true, tagger: 0, start: true },
  ] }));
  mkdirSync(join(home, 'elsewhere'));
  const d = await atHome(home, () => detectInstall({ project, home, probe: live }));
  assert.deepEqual(d.targets.map((t) => [t.ghost, t.tagger, t.start]), [[false, 1, false]]);
  assert.deepEqual(d.elsewhere, [join(home, 'elsewhere')], 'known project installs are named, not touched');
});

// ---- the server's switches (--require-signed, --model-ingest, --no-seals) are choices the wizard keeps: a restart by init or update must not drop one

test('the wizard knows the three switches serve takes, by the names the server uses', () => {
  assert.deepEqual(SWITCHES.map((w) => [w.flag, w.opt, w.stat]), [['--require-signed', 'requireSigned', 'require_signed'], ['--model-ingest', 'modelIngest', 'model_ingest'],
    ['--no-seals', 'noSeals', 'no_seals']]);
});

test('the flag that turns a switch off again: --x gives --no-x, and --no-x gives --x', () => {
  assert.equal(noFlag('--model-ingest'), '--no-model-ingest');
  assert.equal(noFlag('--no-seals'), '--seals');
});

test('the server is started with every choice the wizard keeps, its switches included', () => {
  const base = ['run', '--project', 'S', 'spookling-memory', 'serve', '--folder', '.memory', '--port', '7447'];
  assert.deepEqual(serveArgs({}, 'S', 7447), base);
  assert.deepEqual(serveArgs({ model: 'm', decider: 'd', signed: true }, 'S', 7447), [...base, '--model', 'm', '--decider', 'd', '--require-signed']);
  assert.deepEqual(serveArgs({ signed: false, ingest: false }, 'S', 7447), base);
  assert.deepEqual(serveArgs({ ingest: true }, 'S', 7447), [...base, '--model-ingest']);
  assert.deepEqual(serveArgs({ signed: true, ingest: true }, 'S', 7447), [...base, '--require-signed', '--model-ingest']);
  assert.deepEqual(serveArgs({ unsealed: true }, 'S', 7447), [...base, '--no-seals']);
  assert.deepEqual(serveArgs({ unsealed: false }, 'S', 7447), base, 'seals are on unless the switch is: no flag for that');
});

test('a switch: init\'s flag decides; without one it stays on once recorded or running, and is never forgotten', () => {
  assert.equal(switchChoice({}), false, 'never chosen: off, as before');
  assert.equal(switchChoice({ asked: true }), true);
  assert.equal(switchChoice({ saved: true }), true, 'the last init recorded it: a plain init keeps it');
  assert.equal(switchChoice({ live: true }), true, 'a server started by hand with the flag: taken over');
  assert.equal(switchChoice({ saved: true, live: false }), true, 'the record wins over a server running without it');
  assert.equal(switchChoice({ asked: false, saved: true, live: true }), false, 'only the --no- flag turns it off');
  assert.equal(switchChoice({ asked: true, saved: false, live: false }), true);
});

test('init takes each switch as a flag: on, off with --no-, absent when neither is given, and never both', async () => {
  const got = [], err = process.stderr.write;
  const deps = { home: '/h', cwd: '/c', exit: () => {}, init: async (o) => { got.push(Object.fromEntries(SWITCHES.filter((w) => w.opt in o).map((w) => [w.opt, o[w.opt]]))); return 0; } };
  const init = (...flags) => main(['node', 's', 'init', '--no-anim', ...flags], deps);
  process.stderr.write = () => true;
  try {
    await init();
    await init('--model-ingest');
    await init('--no-model-ingest', '--require-signed');
    assert.equal(await init('--model-ingest', '--no-model-ingest'), 2);
    assert.equal(await init('--require-signed', '--no-require-signed'), 2);
    await init('--no-seals');
    await init('--seals');
    assert.equal(await init('--no-seals', '--seals'), 2);
  } finally { process.stderr.write = err; }
  assert.deepEqual(got, [{}, { modelIngest: true }, { requireSigned: true, modelIngest: false }, { noSeals: true }, { noSeals: false }]);
});

for (const w of SWITCHES) {
  test(`detect: update repeats ${w.flag} from install.json, or from the answering server`, async () => {
    const home = tmp(), project = tmp();
    wireClaude(home, project, 'user', { ghost: true });
    const kept = async (d) => (await atHome(home, () => detectInstall(d))).targets[0][w.opt];
    assert.equal(await kept({ project, home, probe: noServer }), false);
    assert.equal(await kept({ project, home, probe: async () => ({ [w.stat]: true }) }), true, 'started by hand with the flag');
    mkdirSync(join(home, '.spookling'), { recursive: true });
    writeFileSync(join(home, '.spookling', 'install.json'), JSON.stringify({ installs: [
      { harness: 'claude', scope: 'user', project: null, ghost: true, tagger: 0, start: true, [w.opt]: true }] }));
    assert.equal(await kept({ project, home, probe: noServer }), true);
    assert.equal(await kept({ project, home, probe: async () => ({ [w.stat]: false }) }), true, 'a server running without it does not clear the record');
  });
}

// ---- init --update end to end, with fakes on PATH and a temp HOME

const fakeBin = (dir) => {
  mkdirSync(dir, { recursive: true });
  const script = (name, body) => { const p = join(dir, name); writeFileSync(p, `#!${process.execPath}\n${body}\n`); chmodSync(p, 0o755); };
  script('uv', 'process.exit(process.argv[2] === "--version" ? (console.log("uv 0.9.0"), 0) : 0);');
  script('claude', `
const fs = require('fs'), path = require('path'), a = process.argv.slice(2);
if (a[0] === '--version') { console.log('2.1.200 (Claude Code)'); process.exit(0); }
if (a[0] === 'mcp' && a[1] === 'add-json') {
  const f = path.join(process.env.HOME, '.claude.json');
  const j = fs.existsSync(f) ? JSON.parse(fs.readFileSync(f, 'utf8')) : {};
  j.mcpServers = { ...(j.mcpServers || {}), [a[2]]: JSON.parse(a[3]) };
  fs.writeFileSync(f, JSON.stringify(j));
}
if (a[0] === 'mcp' && a[1] === 'remove') { const f = path.join(process.env.HOME, '.claude.json'); const j = JSON.parse(fs.readFileSync(f, 'utf8')); delete j.mcpServers[a[2]]; fs.writeFileSync(f, JSON.stringify(j)); }
`);
};

async function runUpdate({ wire, install, files = {}, stats = {} }) {
  const home = tmp('spk-e2e-'), project = tmp('spk-proj-');
  fakeBin(join(home, 'bin'));
  wire(home, project);
  if (install) { mkdirSync(join(home, '.spookling'), { recursive: true }); writeFileSync(join(home, '.spookling', 'install.json'), JSON.stringify({ installs: install(home, project) })); }
  // the local memory server as the wizard finds it: an address file in this home, stamped replies
  const server = await memoryServer({ home, folder: join(project, '.memory'), reply: () => ({ body: { n_events: 0, tagger: { model: TAGGERS[0].model, via: 'openrouter' }, ...stats } }) });
  try {
    const r = await new Promise((resolve) => {
      const child = spawnSyncAsync(process.execPath, [BIN, 'init', '--update'], {
        cwd: project, input: '', encoding: 'utf8', timeout: 120000,
        env: { PATH: `${join(home, 'bin')}:${process.env.PATH}`, HOME: home, USERPROFILE: home, XDG_CONFIG_HOME: join(home, '.config'), NO_COLOR: '1',
          SPOOKLING_INIT_PORT: String(server.port), OPENROUTER_API_KEY: 'sk-or-test', SPOOKLING_NO_UPDATE_CHECK: '1' },
      });
      resolve(child);
    });
    return { ...r, home, project };
  } finally { await server.close(); }
}
// the server above lives in this process, so the child must not block it
function spawnSyncAsync(cmd, args, o) {
  return new Promise((resolve) => {
    import('node:child_process').then(({ spawn }) => {
      const child = spawn(cmd, args, { cwd: o.cwd, env: o.env });
      let stdout = '', stderr = '';
      child.stdout.on('data', (d) => { stdout += d; });
      child.stderr.on('data', (d) => { stderr += d; });
      child.on('close', (status) => resolve({ status, stdout, stderr }));
      child.stdin.end(o.input);
    });
  }).then((r) => r);
}

const skipWin = { skip: process.platform === 'win32' && 'POSIX fake binaries' };
const NO_PROMPTS = /Write it\?|Copy them\?|Which one\?|\[Y\/n\]|Start it in the background|step \d of 7/;
const settingsOf = (home, project, scope) => atHome(home, () => JSON.parse(readFileSync(settingsPath(scope === 'user' ? home : project, scope), 'utf8')));
const stopCmd = (s) => s.hooks.Stop[0].hooks[0].args[0];

test('init --update: Claude Code, user scope, ghost kept; re-pointed to this version with no prompts', skipWin, async () => {
  const r = await runUpdate({ wire: (home, project) => wireClaude(home, project, 'user', { ghost: true }) });
  assert.equal(r.status, 0, r.stdout + r.stderr);
  assert.doesNotMatch(r.stdout, NO_PROMPTS);
  const s = settingsOf(r.home, r.project, 'user');
  assert.ok(stopCmd(s).includes(`${join('.spookling-memory', VERSION)}`), stopCmd(s));
  assert.ok(s.statusLine?.command.includes('status-line.js'), 'the ghost stays');
  const file = join(r.home, '.spookling', 'install.json');
  assert.equal(statSync(file).mode & 0o777, 0o600);
  const saved = JSON.parse(readFileSync(file, 'utf8'));
  assert.deepEqual(saved.installs.map((i) => [i.harness, i.scope, i.ghost, i.tagger]), [['claude', 'user', true, 0]]);
  assert.equal(saved.version, VERSION);
});

test('init --update: Claude Code in the project plus Codex for the user, ghost off', skipWin, async () => {
  const r = await runUpdate({ wire: (home, project) => { wireClaude(home, project, 'project', { ghost: false }); wireCodex(home, project, 'user'); } });
  assert.equal(r.status, 0, r.stdout + r.stderr);
  assert.doesNotMatch(r.stdout, NO_PROMPTS);
  const s = settingsOf(r.home, r.project, 'project');
  assert.ok(stopCmd(s).includes(join('.spookling-memory', VERSION)));
  assert.equal(s.statusLine, undefined, 'ghost off stays off');
  const codex = atHome(r.home, () => JSON.parse(readFileSync(codexHooksPath(r.home, 'user'), 'utf8')));
  assert.ok(JSON.stringify(codex).includes(join('.spookling-memory', VERSION)));
  const saved = JSON.parse(readFileSync(join(r.home, '.spookling', 'install.json'), 'utf8'));
  assert.deepEqual(saved.installs.map((i) => [i.harness, i.scope]).sort(), [['claude', 'project'], ['codex', 'user']]);
  assert.equal(saved.installs.find((i) => i.harness === 'claude').ghost, false);
});

test('init --update: saved choices beat detection (ghost off in install.json, ghost currently on)', skipWin, async () => {
  const r = await runUpdate({
    wire: (home, project) => wireClaude(home, project, 'user', { ghost: true }),
    install: (home) => [{ harness: 'claude', scope: 'user', project: null, ghost: false, tagger: 0, start: false }],
  });
  assert.equal(r.status, 0, r.stdout + r.stderr);
  assert.equal(settingsOf(r.home, r.project, 'user').statusLine?.command?.includes('status-line.js') ?? false, true, 'an existing ghost is not removed by update');
  assert.deepEqual(JSON.parse(readFileSync(join(r.home, '.spookling', 'install.json'), 'utf8')).installs[0].ghost, false);
});

test('the words init and status use for the switches', () => {
  const [signed, ingest, unsealed] = SWITCHES;
  assert.deepEqual([unsealed.short, ...unsealed.does, ...unsealed.stops], ['records not sealed', 'writes no seals and does not check its records',
    'seals and checks its records', 'the running server still seals its records', 'the running server still writes no seals']);
  assert.match(unsealed.heed, /^Seals are off: an edit made to \.memory\/ outside the server will not be noticed\..*init --seals/); // said each time a server is left running without them
  assert.deepEqual([signed.short, ...signed.does, ...signed.stops], ['stamped requests only', 'takes stamped requests only', 'also takes requests without a stamp',
    'the running server does not require stamps yet', 'the running server still requires stamps']);
  assert.match(ingest.short, /model may write turns/);
  assert.match(ingest.does[0], /memory_ingest/);
  assert.match(ingest.heed, /before each write.*Read the lines.*your own words/); // the one switch that widens what the model can do
  assert.equal(signed.heed, undefined);
});

for (const w of SWITCHES) {
  test(`init --update keeps ${w.flag}, takes it over from a running server, and says when the running one lacks it`, skipWin, async () => {
    const wire = (home, project) => wireClaude(home, project, 'user', { ghost: true });
    const record = (on) => () => [{ harness: 'claude', scope: 'user', project: null, ghost: true, tagger: 0, start: true, ...(on && { [w.opt]: true }) }];
    const savedOf = (r) => JSON.parse(readFileSync(join(r.home, '.spookling', 'install.json'), 'utf8')).installs[0][w.opt];
    const said = (text) => new RegExp(text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));

    const kept = await runUpdate({ wire, install: record(true), stats: { [w.stat]: true } });
    assert.equal(kept.status, 0, kept.stdout + kept.stderr);
    assert.match(kept.stdout, said(w.short));
    if (w.heed) assert.match(kept.stdout, said(w.heed));
    assert.equal(savedOf(kept), true);

    const taken = await runUpdate({ wire, install: record(false), stats: { [w.stat]: true } }); // started by hand with the flag
    assert.equal(taken.status, 0, taken.stdout + taken.stderr);
    assert.equal(savedOf(taken), true);

    const lacking = await runUpdate({ wire, install: record(true) }); // recorded on, but the running server was started without it
    assert.equal(lacking.status, 1, lacking.stdout + lacking.stderr);
    assert.match(lacking.stdout, said(w.does[1]));
    assert.match(lacking.stdout, said(w.stops[0]));
    assert.equal(savedOf(lacking), true, 'the record is not cleared by a run that found a problem');

    const plain = await runUpdate({ wire, install: record(false) });
    assert.equal(plain.status, 0, plain.stdout + plain.stderr);
    assert.doesNotMatch(plain.stdout, said(w.short));
    if (w.heed) assert.doesNotMatch(plain.stdout, said(w.heed));
    assert.equal(savedOf(plain), false);
  });
}

test('init --update with nothing wired says so and changes nothing', skipWin, async () => {
  const r = await runUpdate({ wire: () => {} });
  assert.equal(r.status, 1);
  assert.match(r.stdout, /No Spookling wiring found/);
  assert.equal(existsSync(join(r.home, '.spookling', 'install.json')), false);
});

// ---- a plain init beside a server from before address files: it cannot be found, so init asks to replace it

test('a plain init asks before it stops an older server; a yes replaces it where it ran, a no stops nothing and says what to do', async () => {
  const home = tmp();
  const project = join(home, 'work');
  mkdirSync(join(project, '.memory'), { recursive: true });
  const old = `uv run --project ${home}/.spookling-memory/0.2.0/server spookling-memory serve --folder .memory --port 7447`;
  const run = async ({ answer, command = old }) => {
    writeFileSync(join(project, '.memory', 'server.pid'), `${process.pid}\n`);
    const stopped = [], asked = [];
    const ctx = { project, home, problems: [], skipped: [], written: [], say: async () => {} }; // no ctx.auto: a plain init
    await stopOldServers(ctx, {
      ps: () => command, stop: (pid) => { stopped.push(pid); return true; }, alive: () => false, pause: async () => {}, listener: () => null,
      ask: async (q) => { asked.push(q); return answer; },
    });
    return { stopped, asked, ctx };
  };
  let r = await run({ answer: true });
  assert.equal(r.asked.length, 1);
  assert.match(r.asked[0], new RegExp(`start ${VERSION.replace(/\./g, '\\.')} in its place`));
  assert.deepEqual(r.stopped, [process.pid]);
  assert.deepEqual([r.ctx.serverHome, r.ctx.replacing, r.ctx.problems.length], [project, true, 0]);
  assert.equal(existsSync(join(project, '.memory', 'server.pid')), false);
  r = await run({ answer: false });
  assert.deepEqual(r.stopped, [], 'a no stops nothing');
  assert.equal(r.ctx.replacing, undefined);
  assert.match(r.ctx.problems[0], /from 0\.2\.0 \(pid \d+\) is still running .* stop it, then run init again/);
  assert.equal(existsSync(join(project, '.memory', 'server.pid')), true);
  r = await run({ answer: true, command: '/usr/bin/python3 -m http.server 7447' });
  assert.deepEqual([r.asked, r.stopped, r.ctx.problems], [[], [], []], 'not ours: not asked about, left alone');
  r = await run({ answer: true, command: old.replace('0.2.0', VERSION) });
  assert.deepEqual([r.asked, r.stopped], [[], []], 'the current version is left running');
});

test('a plain init that finds an older server by the usual port but cannot read its folder says which pid to stop', async () => {
  const home = tmp();
  const project = join(home, 'work');
  mkdirSync(project, { recursive: true });
  const old = `${home}/.spookling-memory/0.2.0/server/.venv/bin/python3 ${home}/.spookling-memory/0.2.0/server/.venv/bin/spookling-memory serve --folder .memory`;
  const stopped = [];
  const ctx = { project, home, problems: [], skipped: [], written: [], say: async () => {} };
  await stopOldServers(ctx, { ps: () => old, cwd: () => null, listener: () => 4242, alive: () => true, stop: (pid) => { stopped.push(pid); return true; }, ask: async () => true });
  assert.deepEqual(stopped, [], 'without its folder, a restart would open the wrong memory: not stopped');
  assert.deepEqual(ctx.problems, ['stop pid 4242, then run init again']);
});

test('the pid listening on a port: lsof on macOS and Linux, PowerShell on Windows', () => {
  const calls = [];
  const run = (out, status = 0) => (cmd, args) => { calls.push([cmd, ...args]); return { status, stdout: out }; };
  assert.equal(portListener(7447, run('4242\n'), false), 4242);
  assert.equal(calls[0][0], 'lsof');
  assert.equal(portListener(7447, run('4242\r\n'), true), 4242);
  assert.equal(calls[1][0], 'powershell');
  assert.match(calls[1].at(-1), /Get-NetTCPConnection -LocalAddress 127\.0\.0\.1 -LocalPort 7447 -State Listen/);
  assert.equal(portListener('7447; rm -rf ~', run(''), true), null, 'a port that is not a number never reaches the command line');
  assert.match(calls[2].at(-1), /-LocalPort NaN /);
  assert.equal(portListener(7447, run('', 0), true), null, 'nobody listens');
  assert.equal(portListener(7447, run('4242\n', 1), false), null);
});
