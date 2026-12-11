# spookling-memory server

The memory algorithm and its local server. `spookling_memory/core/` is the algorithm (moved from memory-bench on 24 Oct
2026, `../docs/ORIGIN.md`; memory-bench runs it as its `spookling` adapter); the rest puts it behind an HTTP API on
127.0.0.1, a stdio MCP server, and the server side of Claude Code and Codex hooks.

## Run

```bash
cd server
uv sync
uv run spookling-memory serve --folder .memory          # 127.0.0.1 only; port 7447, or a free one when it is taken
uv run spookling-memory serve --folder .memory --port 8800 --model anthropic/claude-haiku-4.5
uv run spookling-memory serve --folder .memory --model codex       # tag through your Codex subscription
uv run spookling-memory serve --folder .memory --require-signed    # answer only requests that carry this server's stamp
uv run spookling-memory serve --folder .memory --model-ingest      # offer the memory_ingest MCP tool: the model may write turns, each call after the user's yes
uv run spookling-memory mcp                             # stdio MCP; finds serve through its address file
uv run spookling-memory export --folder .memory memory.spookling   # server stopped
uv run spookling-memory import --folder .memory memory.spookling   # into an empty folder
uv run pytest                                           # offline: stub triage, no model calls (the server and core/)
```

Tagging and the slow path call the tagger `--model` picks. `subscription.backend()` is the one place a model id is
mapped to a backend:

| `--model` | backend | needs |
|---|---|---|
| `typesafe/jev-router` (Jev), or any OpenRouter id | `core/models.py`, OpenRouter | `OPENROUTER_API_KEY` (or `~/spookling-rig/openrouter.env`) |
| `anthropic/claude-haiku-4.5` (the default), any `anthropic/` id | the Anthropic API when `ANTHROPIC_API_KEY` is set (`core.models.BACKEND = "anthropic"`), else OpenRouter | `ANTHROPIC_API_KEY` |
| `codex` | your Codex subscription: `codex exec` per call, `gpt-6-luna`, read-only, from an empty temp folder | the `codex` CLI on PATH, logged in with ChatGPT (Plus or higher); check with `codex login status` |

`codex` is a subprocess per call with the prompt on stdin, so it is slower (several seconds per chat), its replies are
not cached, and it runs under your own plan's limits and terms. The server removes `OPENAI_API_KEY` and `CODEX_API_KEY`
from its environment (so the bill stays on the plan), sets `SPOOKLING_TAGGING=1` (the hooks exit at once under it), and
kills its process tree after 90 s. Flags and sources: `../docs/subscription-taggers.md`. Without a key, or with the CLI
missing, failing or timing out, a call that needs the model answers 503 with the reason and the server keeps running. One process owns a folder (an OS lock on `lock`: `fcntl.flock` on macOS and Linux,
`msvcrt.locking` on Windows, released if the process dies); run `serve` once, and the hooks and the MCP server find it
through its address file ([Finding the server](#finding-the-server-and-stamps)).
`serve` listens at once and opens the folder in the background (6 s for 3,201 turns and 1,152 judgements). A call
waits up to 10 s for the open, or for a rebuild that holds the store, then answers 503 with `Retry-After: 5`; a
failed open stops the server with the reason in its log. Model replies (tagger, slow path, Jev) are cached in
`cache.sqlite` in the memory folder, and with the vectors extra the embedder's in `vectors.sqlite` beside it (caches: not
archived; the wizard's `.memory/.gitignore` keeps them out of git).

## Platforms

macOS, Linux and Windows, Python 3.12 (uv fetches it if missing). Tested on WSL2 Ubuntu and native Windows 11; not
run on macOS.

- **Self-contained**: `uv sync` here needs nothing else; the algorithm is `spookling_memory/core/`. memory-bench depends
  on this package, not the other way round. The npm package carries this folder (pyproject, uv.lock and the sources), and
  `init` copies it to `~/.spookling-memory/<version>/server` (`%LOCALAPPDATA%\spookling-memory\<version>\server` on
  Windows) and runs it from there.
- **Records** are UTF-8 with `\n` line ends on every OS and split on `\n` only, so a `.memory/` folder copied between
  machines opens unchanged.
- **Windows**: run the server with `PYTHONUTF8=1` (the wizard sets it). Python reads files in the locale encoding
  unless told otherwise (the core's `classes.json` included), cp1252 on Windows, which garbles words such as "café". uvicorn runs on asyncio (no uvloop is
  installed). Stop it with Ctrl-C, or `taskkill /PID <pid> /T /F`; the forced stop leaves the adapter's temporary
  copy of the log in `%TEMP%\spookling-log-*`.
- **Local models** (sentence-transformers, this package's `vectors` extra: `uv sync --extra vectors`) are optional
  and not installed by `uv sync`: the server runs keyword-only without them. `SPOOKLING_LOCAL_MODELS=0` turns them off when installed.
- **tiktoken** counts tokens for the recall budget and downloads its `cl100k_base` file (about 1.7 MB) on first use,
  into `TIKTOKEN_CACHE_DIR`, or `data-gym-cache` under the system temp dir (`%TEMP%` on Windows) when unset. On a
  machine without network, copy that cache over first, or set `TIKTOKEN_CACHE_DIR` to a folder that has it.

## Finding the server, and stamps

No caller assumes a port. `serve` binds `--port` (7447), or a free port when another program holds it, and then writes
its address file. The file is the only way to the server: `SPOOKLING_MEMORY_URL`, which older versions read, is not
read any more.

**The address file** is `~/.spookling/servers/<id>.json`, `<id>` being the first 32 hex characters of the SHA-256 of
the memory folder's real path:

```json
{"v": 1, "port": 7447, "pid": 4242, "secret": "<64 hex>", "started": 1796000000.0, "folder": "/home/you/proj/.memory", "model_ingest": false, "seen": 1796000060.0}
```

It is written whole (a temp file, then a rename), mode `0600` in a `0700` folder, with a new secret at every start, and
removed on a clean stop. A stop that reaches the server in its first moments, before it serves, is a kill like any
other: the file stays, names a process that is gone, and callers ignore it. It is not in `.memory/`: a project folder
is often writable by other accounts and is synced or committed. `address.py` writes and reads it; `hooks/local.cjs`
and `hooks/local.sh` read it.

**Which file a caller believes.** One that is whole, that only this user can write (checked on macOS and Linux), whose
pid is running, and that was written or confirmed (`seen`) since the last boot. With no such file a caller sends
nothing. A caller takes the server of its own memory folder first, else the user's only running server, else, with
several, the one on 7447.

**Stamps** are HMAC-SHA256 with the secret, over these parts joined by newlines:

| | parts | headers |
|---|---|---|
| request | `spookling-request-v1`, METHOD, path with query, nonce, time (whole seconds), SHA-256 of the body | `x-spookling-nonce`, `x-spookling-time`, `x-spookling-proof` |
| reply | `spookling-reply-v1`, the request's nonce, status, the `x-spookling-pulse` header (empty when absent), SHA-256 of the body | `x-spookling-proof` |

The nonce is 32 hex characters, new for every request. Every reply to a request that carries one is stamped, errors,
401 and 503 included. A caller prints or uses a reply only when its
stamp is right. A request with a wrong stamp is refused with 401 whether or not `--require-signed` is on. There are three
implementations (`signing.py`, `hooks/local.cjs`, `hooks/local.sh`); `cli/test/fixtures/stamp-vectors.json` holds them
to the same answers.

**`--require-signed`** (off by default). On: a request without a stamp gets 401 before its body is read; a stamped
request gets 401 when its time is not whole seconds within 300 s of this server's clock, or when its nonce was used
before (nonces are kept for twice that window). Off: time and nonce are not checked, so a clock that is off (WSL beside
Windows) does not switch memory off, and any local program can call the server without a stamp, as before.

**The server watches its own file.** Every 60 s it reads the file. If it is gone, unreadable or not what this server
wrote, the server puts its own back and records a finding: a warning in `server.log`, `address_alerts` in `/v1/stats`
(the last 5), and once, on the next `user-prompt-submit` hook, an `alert` field in the `x-spookling-pulse` header, which
the `.js` hook and the Codex hook show to the user (never to the model). A file found at start that names another
running program is reported the same way. No finding holds the secret. Each look also writes `seen`. This detects a
change; it does not prevent one.

**By hand.** `spookling api <METHOD> <path> [<json> | -] [-o <file>]` finds the server and stamps the request, as the
hooks do: `spookling api GET /v1/stats`. `curl` still works against a server without `--require-signed`, on the port the
address file names.

## Endpoints

| method and path | body | answer |
|---|---|---|
| `POST /v1/ingest` | `{id, ts?, turns: [{role, content}], agent?, tail?}` | `{logged}`: new turns. `tail: true` means `turns` is the whole conversation so far; only the unlogged end is logged, as `<id>#<n>` stamped now. `agent` says who wrote the lines (default `user`); `agent: "mcp"`, which the `memory_ingest` tool sends, is 403 unless the server runs with `--model-ingest` |
| `POST /v1/retrieve` | `{question, ts?}` | `{context, digest, strong}` |
| `POST /v1/compact` | `{session_id}` | `{block, kept}`: the `<invariant>` survivor block, and how many items were kept |
| `POST /v1/reset` | `{note?}` | the reset ruling |
| `POST /v1/reset/undo` | `{}` | the undo ruling |
| `GET /v1/export` | | the archive (`application/gzip`) |
| `POST /v1/import` | the archive, `application/octet-stream` | `{events, judgements}`; the memory must be empty |
| `GET /v1/stats` | | store counts, `reset`, `before_reset`, `tagger` (`{model, via}`, via `openrouter`, `anthropic` or `codex`), `require_signed`, `model_ingest`, `address_alerts` (`[{at, what}]`, what the server found when it looked at its address file) |
| `POST /v1/hook/{user-prompt-submit,pre-compact,stop}` | the host hook's stdin JSON (`harness: "codex"` for Codex) | what the hook prints |

`ts` is ISO 8601, default now. A refused change (a reset that predates the log, an import into a memory that is not
empty, nothing to undo, a bad timestamp) is 409 with the reason; a store still opening or rebuilding is 503 with
`Retry-After`. A hook body is read as sent: empty is `{}`, and only a body that is not one JSON object is 400 with the
reason (logged once per kind). Every POST must be `application/json` (or
`application/octet-stream` for import) and the Host must be 127.0.0.1 or localhost; with no CORS configured, a web page
cannot drive the server. A wrong stamp, or with `--require-signed` a missing, late or repeated one, is 401 with the
reason. The MCP tools are `memory_retrieve`, `memory_compact`, `memory_reset`
(`undo: true` reverses), `memory_export`, `memory_import`, `memory_stats`, `memory_ingest` only while the server runs
with `--model-ingest` (below), plus the team tools (`team_sessions`,
`team_session`, `team_orgs`, `memory_share`, `memory_share_status`, `memory_autoshare`, `memory_delete`) and the project
rules tools, which call the node CLI (`cli/src/team-invoke.js`) so the login token never enters this process:
`project_rules(org="")` lists the current folder's project rules (read-only). `project_rule_set(text, replaces_rule_id="", org="")`
and `project_rule_remove(rule_id, org="")` write nothing and open no dialog: they check the change (the org picker only with several
orgs and none named) and return `needsUserConfirmation` with `slashCommand` (the `/spookling-rules ...` line the user types in the chat;
typing it is the confirmation) and `command` (`spookling rules set|remove ...`, for a terminal). This process has no write path:
the node bridge has no `rules-set` or `rules-remove`. The server instructions tell the model that it never changes a rule, never
runs the line or the command itself, never claims the user agreed, and raises a conflict with a rule before writing code.
The rules themselves reach the model from the cloud engine (hooks, cloud mode only): at session start and on any prompt after a rule changed. This server holds none of them and keeps no copy.

**`--model-ingest`** (off by default) decides whether the model may write turns. There are two checks, and both read
the server's own setting, fixed when it starts:

- **The tool.** The MCP process reads the server's address file each time tools are listed or called, and offers
  `memory_ingest` only when the file says `model_ingest: true`. Otherwise the tool is not listed and a call to it is
  an unknown tool. No server means no tool. A client that lists tools once keeps its list until a new session.
- **The server.** `/v1/ingest` answers 403 to `agent: "mcp"` unless it was started with the flag, so an address file
  edited to claim the switch gains nothing.

With the switch on, each call asks the user in a dialog (MCP elicitation) that shows the session id, the date and every
line whole, each as a quoted string so a line cannot pose as the next one or as the question. Only a ticked yes writes;
the lines are logged with `agent: "mcp"`. A decline, a cancel or an unticked box writes nothing and tells the model not
to ask again. A client that cannot show the dialog writes nothing and no command is handed over. One call holds at most
20 turns and 4,000 characters in all (`mcp.py`, `INGEST_LINES`, `INGEST_CHARS`); more is refused, never cut. Secrets
are masked on `/v1/ingest` as they are in turns from the hooks; code and long lines are kept, which the hooks drop or cut.

## Hooks

`../hooks/*.js` (node, any OS) and `../hooks/*.sh` (bash, curl and one of `sha256sum`, `shasum` or `openssl`; macOS and
Linux) find the server through its address file, send the hook's JSON to `/v1/hook/<event>` in one stamped request, and
print the reply only when it carries the server's stamp ([Finding the server](#finding-the-server-and-stamps)). They
always exit 0 (at once, sending nothing, when `SPOOKLING_TAGGING` is set), so a stopped server never blocks Claude; they give a connect 1 second. Stop logs
the turns not yet logged (the server reads `transcript_path`, and adds `last_assistant_message` when the file has not
caught up), PreCompact does the same and then keeps the session's rules, decisions, values, dates, paths and names,
and UserPromptSubmit adds the recalled block as `additionalContext`, cut at 10,000 characters, Claude Code's cap. A
`C:\...` transcript path from a Windows Claude Code is read through `/mnt/c` when the server runs in WSL. What is
logged is the user's own words and every piece of the assistant's prose (a text after a tool call is its own entry), cleaned by
`hooks.clean()`: no `<x-y>` wrapper blocks (system reminders, task notifications, pastes, our own blocks), no fenced
code, no line that looks like JSON, a log, a stack trace, a shell or diff line or a terminal table, no line that is
mostly not letters, API keys and `*_TOKEN=`-style values masked, at most 30,000 characters a turn. A turn that cleans
to nothing (a task notification) keeps its place but is not logged; its tail part is then `<id>#<from>-<to>`. In
`.claude/settings.json` (exec form: no shell, so no path needs quoting; Claude Code v2.1.139 or later):

```json
{"hooks": {
  "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "node", "args": ["/path/to/hooks/user-prompt-submit.js"]}]}],
  "PreCompact": [{"hooks": [{"type": "command", "command": "node", "args": ["/path/to/hooks/pre-compact.js"]}]}],
  "Stop": [{"hooks": [{"type": "command", "command": "node", "args": ["/path/to/hooks/stop.js"]}]}]
}}
```

The hook contract was checked against the Claude Code docs on 21 Oct 2026: `../docs/claude-code-facts.md`. The
transcript line format `hooks.turns()` reads is internal to Claude Code and changes between versions; it was checked
against what 2.1.283 writes.

`../hooks/spookling-codex.cjs` uses these same endpoints, adding `harness: "codex"` so capture reads Codex rollout messages
instead of Claude Code's transcript format. It skips duplicate event records, developer context, reasoning,
commentary and tool output, then uses the existing `clean()` and tail deduplication. SessionStart checks `/v1/stats`;
only checked health/recall responses produce ready/active ghost messages. Stop and PreCompact stay silent. Install,
trust and uninstall details: [Codex](../cli/README.md#codex).


## Reset

`POST /v1/reset` appends one ruling `{step: "reset", at: T, upto: the log's last seq, note}` to the judgement log.
Nothing is deleted.

- **Facts.** Every fact row open at T is closed at T (true until T's day). The adapter's fold is wrapped
  (`reset.fold`) so the cut is applied at the ruling's place in the log. Every full tidy and every restart rebuilds the
  facts with the reset in place. With no active reset, the fold is the adapter's own.
- **Turns and events** recorded before the reset are flagged `before_reset`. A question whose date reaches before T (a
  date, a period, "since X" or an anchor that starts before T's day) is answered from the whole memory. Every other
  question is answered from a view rebuilt from the records after the reset only, so nothing earlier can reach it.
- **Rules and keepers** from before T are not pinned in `<rules>` or `<invariant>`. They stay in the data.
- **Undo.** `POST /v1/reset/undo` appends the reverse ruling. The fold skips that cut and every view is as before.
- **Guards.** A reset cannot predate a turn already logged. After a reset, a session dated before it is refused.

So the facts follow a ruling the fold replays, and retrieval follows a view chosen by the latest active ruling.

## Archive

A `.spookling` file is a tar.gz with three members:

| member | contents |
|---|---|
| `manifest.json` | `{"format": "spookling-memory", "version": 1, "created", "adapter", "counts": {"log", "judgements"}}` |
| `log.jsonl` | the log, one turn per line (`seq, hash, agent, session_id, turn_index, role, ts, text`) |
| `judgements.jsonl` | every adapter decision and every server ruling (`compact`, `reset`, `reset_undo`), one per line |

These are the same two files a memory folder holds, line for line. Import reads the members in memory only, checks the
format, version and line counts, and rebuilds every view with `settle()`. The same question gets the same context
before and after.

## Limits

- Claude Code takes at most 10,000 characters of `additionalContext` per prompt (about 2,500 tokens), so a longer
  recalled block loses its end there. ponytail: cut, not shaped; give the hook its own smaller recall budget if the
  cut starts dropping what matters.

- The after-reset view is rebuilt from zero after every change, as the adapter's full sleep is.
- How often each fact was used (the INDEX page's ordering) is not persisted. After a restart, the page's order can
  differ until the facts are used again.
- If PreCompact runs during a turn, the assistant's partial reply is logged. The rest of that reply is not logged
  later.
- The address file and the stamps keep out other programs that do not run as this user. A program that runs as this
  user can read the secret; the server's watch on its file reports a change after the fact and prevents none.
- A stamp does not hide a request. If a server is killed without removing its file, and both its pid and its port are
  then taken by other programs while the machine stays on, hook payloads reach the program on that port until the
  server starts again (its replies are rejected). A clean stop removes the file and a reboot makes it stale.
- Without `--require-signed`, any local program can call every endpoint (export, reset, ingest) without a stamp.
- `--model-ingest` guards the `memory_ingest` tool, not the endpoint: a caller of `/v1/ingest` that names no writer, or
  another one, is taken as before. `agent` is a label a caller gives itself, and nothing that builds facts or rules
  reads it.
- With `--model-ingest`, the user's yes in the dialog is the only check. An approved line stays in the log, and one
  marked `user` is treated as the user's own words. Text the model read elsewhere can still make it ask.
- The `.sh` prompt hook prints the server's body as it is and does not show the `alert` from the pulse header.
- On Windows, fast startup does not reset the uptime the "since the last boot" check reads, so after a shutdown with
  fast startup only the pid check tells a left-behind file from a live one.
