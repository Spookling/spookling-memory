"""Stamps: proof that a request or a reply was made by someone who holds this server's secret (see address.py).

A stamp is HMAC-SHA256 over the message, keyed with the secret; it travels in a header and the body stays as it was.
The caller picks a fresh nonce per request, and the reply's stamp covers that nonce, so an old reply cannot be replayed.
With `serve --require-signed` a request must carry a stamp, a time close to this server's clock and a nonce not used
before (Seen), so a request that someone recorded cannot be sent again either.
The same recipe is in hooks/local.cjs and the .sh hooks; cli/test/fixtures/stamp-vectors.json holds all three to it."""
from __future__ import annotations

import hashlib
import hmac
import re
import time
from collections import deque

from starlette.responses import JSONResponse

NONCE, TIME, PROOF = "x-spookling-nonce", "x-spookling-time", "x-spookling-proof"
PULSE = "x-spookling-pulse"  # a hook call's counts as JSON, for the status line; the body stays what Claude Code reads
NONCE_RE = re.compile(r"[0-9a-f]{32}")
REQUEST, REPLY = "spookling-request-v1", "spookling-reply-v1"
TIME_RE = re.compile(r"[0-9]{1,12}")  # whole seconds since 1970, as every caller sends it
WINDOW_S = 300  # with stamps required: how far a request's time may be from this server's clock


def _stamp(secret: str, *parts: str) -> str:
    return hmac.new(bytes.fromhex(secret), "\n".join(parts).encode("utf-8"), hashlib.sha256).hexdigest()


def request_proof(secret: str, method: str, target: str, nonce: str, at: str, body: bytes) -> str:
    """target: the path as sent, with ?query when there is one."""
    return _stamp(secret, REQUEST, method.upper(), target, nonce, at, hashlib.sha256(body).hexdigest())


def reply_proof(secret: str, nonce: str, status: int, pulse: str, body: bytes) -> str:
    """pulse: the x-spookling-pulse header as sent, "" without one: the callers read it, so the stamp covers it."""
    return _stamp(secret, REPLY, nonce, str(status), pulse, hashlib.sha256(body).hexdigest())


class Seen:
    """The nonces of the stamped requests taken lately. A request is taken only while its time is within `window` of
    the clock, so a nonce kept for 2 x window after it arrived is kept for as long as its request could come again."""

    def __init__(self, window: float = WINDOW_S, clock=time.time):
        self.window, self.clock = window, clock
        self.nonces: set[str] = set()
        self.order: deque[tuple[float, str]] = deque()  # (forget after, nonce), oldest first

    def refuse(self, nonce: str, at: str) -> str | None:
        """Why this request is not taken; None when it is, and its nonce is remembered. Call it only for a request
        whose stamp is right: a program without the secret must not be able to fill the memory or use up a nonce."""
        now = self.clock()
        if not TIME_RE.fullmatch(at) or abs(now - int(at)) > self.window:
            return f"the request's time is not within {self.window:g} s of this server's clock"
        while self.order and self.order[0][0] < now:
            self.nonces.discard(self.order.popleft()[1])
        if nonce in self.nonces:
            return "this request was received before (its nonce was used before)"
        self.nonces.add(nonce)
        self.order.append((now + 2 * self.window, nonce))
        return None


def _refusal(detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail}, 401)


class Stamps:
    """ASGI wrapper, outermost: stamps every reply to a request that carries a nonce (errors and 503s too), and
    refuses a request whose stamp is wrong. A request with no stamp passes, so plain curl still works, unless
    `required` (serve --require-signed): then it is refused, and so is a stamped request whose time is far from the
    clock or whose nonce was used before."""

    def __init__(self, app, secret: str | None, pulse_header: str, required: bool = False):
        self.app, self.secret, self.pulse = app, secret, pulse_header.encode("latin-1")
        self.seen = Seen() if required else None

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not self.secret:
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        nonce = headers.get(NONCE, "")
        if not NONCE_RE.fullmatch(nonce):
            nonce = ""
        out = self._stamping(send, nonce) if nonce else send
        proof = headers.get(PROOF)
        if proof is None:
            if self.seen is None:
                return await self.app(scope, receive, out)
            return await _refusal("this server takes stamped requests only (serve --require-signed)")(scope, receive, out)

        chunks, more = [], True
        while more:  # the whole body: the stamp covers it
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunks.append(message.get("body", b""))
            more = message.get("more_body", False)
        body = b"".join(chunks)
        target = scope.get("raw_path", scope["path"].encode("utf-8")).decode("latin-1")
        if scope.get("query_string"):
            target += "?" + scope["query_string"].decode("latin-1")
        want = request_proof(self.secret, scope["method"], target, nonce, headers.get(TIME, ""), body)
        if not nonce or not hmac.compare_digest(proof.encode("latin-1"), want.encode("latin-1")):
            return await _refusal("the request's stamp does not match this server's secret")(scope, receive, out)
        why = self.seen.refuse(nonce, headers.get(TIME, "")) if self.seen is not None else None
        if why:
            return await _refusal(why)(scope, receive, out)

        replayed = False

        async def again():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, again, out)

    def _stamping(self, send, nonce: str):
        start, parts = None, []

        async def stamped(message):
            nonlocal start
            if message["type"] == "http.response.start":
                start = message  # held until the body is whole: its stamp is a header
            elif message["type"] == "http.response.body" and start is not None:
                parts.append(message.get("body", b""))
                if message.get("more_body", False):
                    return
                body = b"".join(parts)
                headers = list(start.get("headers", []))
                pulse = next((v for k, v in headers if k.lower() == self.pulse), b"").decode("latin-1")
                proof = reply_proof(self.secret, nonce, start["status"], pulse, body)
                headers.append((PROOF.encode("latin-1"), proof.encode("latin-1")))
                await send({**start, "headers": headers})
                await send({"type": "http.response.body", "body": body, "more_body": False})
                start = None
            else:
                await send(message)

        return stamped
