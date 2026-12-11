"""Local HTTP API. A browser page can reach 127.0.0.1 too, hence the Host check and JSON-only POSTs (no CORS)."""
from __future__ import annotations

import io
import json
import threading
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from pydantic_core import PydanticSerializationError
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import address, agents, hooks
from .signing import Stamps
from .portability import read_archive
from .store import Busy, Store

HOST, PORT = address.HOST, address.PORT
POST_TYPES = ("application/json", "application/octet-stream")
WAIT = 10  # seconds before a 503: under the hooks' 15 s, so they hear back


class TurnIn(BaseModel):
    role: Literal[agents.ROLES]
    content: str


class SessionIn(BaseModel):
    id: str
    ts: str | None = None
    turns: list[TurnIn]
    agent: str = agents.USER
    tail: bool = False  # turns is the whole conversation so far


class BackfillIn(BaseModel):
    session_id: str
    transcript_path: str
    harness: Literal["claude", "codex"] = "claude"


class QuestionIn(BaseModel):
    question: str
    ts: str | None = None


class SessionRef(BaseModel):
    session_id: str


class NoteIn(BaseModel):
    note: str = ""


class SeenIn(BaseModel):
    upto: str  # the seal of the last finding the user was shown (integrity.unseen)


def create_app(store: Store, secret: str | None = None, require_signed: bool = False, watch=None,
               model_ingest: bool = False) -> FastAPI:
    """`model_ingest` (serve --model-ingest): turns written by the memory_ingest MCP tool are taken. Off, they are
    refused here too, whatever the MCP process believes."""
    if require_signed and not secret:
        raise ValueError("require_signed needs the server's secret: there is nothing to check a stamp against")
    app = FastAPI(title="Spookling Memory", version="0.2.9")
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[HOST, "localhost"])

    @app.middleware("http")
    async def no_simple_posts(request: Request, call_next):
        if request.method == "POST" and request.headers.get("content-type", "").split(";")[0].strip() not in POST_TYPES:
            return JSONResponse({"detail": "send content-type application/json (application/octet-stream for /v1/import)"}, 415)
        return await call_next(request)

    @app.exception_handler(ValueError)
    async def refused(request: Request, e: ValueError):
        if isinstance(e, PydanticSerializationError):  # a ValueError too, but our bug: a 500, not a 409
            raise e
        return JSONResponse({"detail": str(e)}, 409)

    @app.exception_handler(RuntimeError)
    async def unavailable(request: Request, e: RuntimeError):  # the writer model failed, or Busy
        busy = {"Retry-After": str(Busy.retry_after)} if isinstance(e, Busy) else None
        return JSONResponse({"detail": str(e)}, 503, headers=busy)

    @app.post("/v1/ingest")
    def ingest(s: SessionIn) -> dict:
        if s.agent == agents.MCP and not model_ingest:
            raise HTTPException(403, "this server takes no turns written by the model: it was started without --model-ingest")
        # masked only: a turn written over MCP is otherwise stored as sent, so no limit, which would drop the end of a long one
        turns = [t.model_dump() | {"content": hooks.mask_secrets(t.content, limit=None)} for t in s.turns]
        out = {"logged": store.ingest(s.id, turns, s.ts, s.agent, s.tail)}
        note = store.model_note()  # the turns are saved either way; say when the model could not read them yet
        return out | {"note": note} if note else out

    @app.post("/v1/backfill")
    def backfill(b: BackfillIn) -> dict:
        """Log the turns of one transcript file that the LOG does not hold yet, replies an earlier version dropped included;
        a repeat adds nothing."""
        agent = "codex" if b.harness == "codex" else "claude-code"
        out = {"logged": hooks.log_transcript(store, agent, b.session_id, b.transcript_path, patient=True, recover=True)}
        note = store.model_note()
        return out | {"note": note} if note else out

    @app.post("/v1/retrieve")
    def retrieve(q: QuestionIn) -> dict:
        return store.retrieve(q.question, q.ts)

    @app.post("/v1/compact")
    def compact(s: SessionRef) -> dict:
        return store.compact(s.session_id)

    @app.post("/v1/reset")
    def reset(n: NoteIn) -> dict:
        return store.reset(n.note)

    @app.post("/v1/reset/undo")
    def undo() -> dict:
        return store.undo_reset()

    @app.get("/v1/export")
    def export() -> Response:
        buf = io.BytesIO()
        store.export(buf)
        return Response(buf.getvalue(), media_type="application/gzip",
                        headers={"content-disposition": 'attachment; filename="memory.spookling"'})

    @app.post("/v1/import")
    async def import_(request: Request) -> dict:
        """A changed archive is a 409 and loads nothing; `note` in the reply says what could not be verified."""
        log, dec, _ = read_archive(io.BytesIO(await request.body()))
        return await run_in_threadpool(store.restore, log, dec)

    @app.post("/v1/integrity/seen")
    def seen(s: SeenIn) -> dict:
        """The user looked at what the checks found (`spookling check`): the notice under each prompt stops. On purpose
        there is no MCP tool for it: the model is not the one who should say the user has looked."""
        return store.seen(s.upto)

    @app.get("/v1/stats")
    def stats() -> dict:
        return store.stats() | {"require_signed": require_signed, "model_ingest": model_ingest, "no_seals": not store.seals,
                                "address_alerts": watch.report() if watch else []}

    said: set[str] = set()

    @app.post("/v1/hook/{event}")
    async def hook(event: str, request: Request, tasks: BackgroundTasks):
        """Read by hand: as `payload: dict`, FastAPI answered an empty body 422 and said nothing."""
        if event not in hooks.EVENTS:
            raise HTTPException(404, f"hook events: {', '.join(hooks.EVENTS)}")
        body = await request.body()
        try:
            payload = hooks.payload(body)
        except ValueError as e:
            kind = str(e).split(" at character")[0]
            if (event, kind) not in said:
                said.add((event, kind))
                hooks.LOG.warning("hook %s: %d-byte body refused, logged once per kind: %s; it starts %r", event,
                                  len(body), e, body[:80])
            return JSONResponse({"detail": str(e)}, 400)
        if event == "stop":  # reply at once: the tagging runs after the response
            tasks.add_task(quietly, store, event, payload)
            return {}
        try:
            body, pulse = await run_in_threadpool(hooks.handle, store, event, payload)
        except Exception as e:  # noqa: BLE001  # a hook never fails Claude Code: no recall this time
            hooks.LOG.warning("hook %s: answered with nothing (%s: %s)", event, type(e).__name__, e)
            body, pulse = {}, {}
        if event == "user-prompt-submit":
            # for the user, not the model: the address file was touched (told once), the records were changed
            # outside the server (told on every prompt until the user marks it as seen)
            alerts = [a for a in (watch.tell() if watch is not None else None, store.notice()) if a]
            if alerts:
                pulse = {**pulse, "alert": " ".join(alerts)}
        return JSONResponse(body, headers={hooks.PULSE: json.dumps(pulse, separators=(",", ":"))} if pulse else None)

    app.add_middleware(Stamps, secret=secret, pulse_header=hooks.PULSE, required=require_signed)
    return app


def quietly(store, event: str, payload: dict) -> None:
    """After the reply an error cannot reach Claude: log it; the next Stop logs the turns."""
    try:
        hooks.handle(store, event, payload)
    except Exception as e:  # noqa: BLE001
        hooks.LOG.warning("hook %s: the turns were not logged this time (%s: %s)", event, type(e).__name__, e)


def serve(folder: str, port: int = PORT, require_signed: bool = False, model_ingest: bool = False,
          watch_s: float = address.PERIOD_S, seals: bool = True, **adapter) -> None:
    """Listens at once; the folder opens in the background, 503 until then. `port`, or a free one when it is taken:
    callers find the server through its address file, not by the port. `require_signed`: only requests that carry
    this server's stamp are taken (see signing.py); off, any program on this machine may call. `model_ingest`: the
    memory_ingest MCP tool is offered and its turns are taken; off, the model has no write tool. `watch_s`: how often
    the server looks at its own address file (address.Watch). `seals` (off with serve --no-seals): the records are
    sealed and checked (integrity.py, Store)."""
    import uvicorn

    store = Store(folder, background=True, wait=WAIT, seals=seals, **adapter)  # the folder's lock first: one address file per folder
    try:
        sock = address.bind(HOST, port)
    except OSError:
        store.close()
        raise
    listening = sock.getsockname()[1]
    if listening != port:
        hooks.LOG.warning("port %d is held by another program: listening on %d instead", port, listening)
    before = address.load(address.path(folder))
    here = address.write(folder, listening, model_ingest)
    watch, stop = address.Watch(folder, here, before, hooks.LOG), threading.Event()
    app = create_app(store, here["secret"], require_signed, watch, model_ingest)

    @asynccontextmanager
    async def lifespan(_):
        yield
        # here too: uvicorn re-raises SIGINT or SIGTERM after shutdown, which ends the process before a finally runs
        stop.set()
        watch.close()  # removes the file, and no later look brings it back
        store.close()

    app.router.lifespan_context = lifespan
    server = uvicorn.Server(uvicorn.Config(app, host=HOST, port=listening))
    if require_signed:  # after uvicorn set up logging: an info line before that is dropped
        hooks.LOG.info("stamped requests only (--require-signed): a request without this server's stamp gets 401")
    if model_ingest:
        hooks.LOG.info("the model may write turns (--model-ingest): the memory_ingest MCP tool is offered")
    if not seals:
        hooks.LOG.warning("seals are off (--no-seals): log.jsonl and judgements.jsonl are not sealed or checked, so an "
                          "edit made to them outside the server will not be noticed")

    def opened():
        store.ready.wait()
        if store.failed is not None:
            hooks.LOG.error("%s could not be opened: %r", folder, store.failed)
            server.should_exit = True

    threading.Thread(target=opened, daemon=True).start()
    threading.Thread(target=watch.run, args=(stop, watch_s), daemon=True).start()
    try:
        server.run(sockets=[sock])
    finally:
        stop.set()
        watch.close()
        store.close()  # covers a failed start
    if store.failed is not None:
        raise store.failed
