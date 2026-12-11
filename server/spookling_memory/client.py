"""One stamped request to the local memory server, for callers in Python (the MCP tools): hooks/local.cjs in Python.

The server is found through its address file (address.py), asked on 127.0.0.1 with a stamped request (signing.py), and
believed only when its reply carries its stamp. A program that merely holds the usual port is never spoken to. The file
is the only way to the server: SPOOKLING_MEMORY_URL, which older MCP entries still set, is not read any more."""
from __future__ import annotations

import hmac
import http.client
import os
import secrets
import time
from pathlib import Path

from . import address
from .signing import NONCE, PROOF, PULSE, TIME, reply_proof, request_proof

CONNECT_S = 2  # a dead port on WSL's mirrored network is dropped, not refused: without this a call would hang there
REPLY_S = 300  # an import or a rebuild can take minutes


class NoServer(RuntimeError):
    """why: 'no-server' (no live address file: nothing was sent), 'no-answer' (nothing accepted the connection),
    'no-reply' (connected, then silence or a broken reply), 'not-spookling' (a reply without the server's stamp: not
    believed)."""

    def __init__(self, why: str):
        super().__init__(why)
        self.why = why


def folder_of(env=os.environ) -> Path | None:
    """The memory folder this process means, as the hooks choose it: the project's .memory, else ~/.memory. With
    neither, the folder init wired this entry for (SPOOKLING_MEMORY_FOLDER), when it gave one."""
    for d in (env.get("CLAUDE_PROJECT_DIR") or os.getcwd(), Path.home()):
        if (Path(d) / ".memory").exists():
            return Path(d) / ".memory"
    return Path(env["SPOOKLING_MEMORY_FOLDER"]) if env.get("SPOOKLING_MEMORY_FOLDER") else None


def where(folder=None, env=os.environ) -> dict | None:
    """The address file of the live server this process means (address.find), or None. Read from disk: nothing is sent."""
    return address.find(folder if folder is not None else folder_of(env))


def request(method: str, route: str, body: bytes = b"", ctype: str = "application/json", folder=None, env=os.environ,
            reply_s: float = REPLY_S) -> tuple[int, bytes, str]:
    """(status, body, pulse header) of a reply that carries the server's stamp; NoServer otherwise. Always to
    127.0.0.1, on the port the address file names."""
    info = where(folder, env)
    if not info:
        raise NoServer("no-server")
    nonce, at = secrets.token_hex(16), str(int(time.time()))
    headers = {NONCE: nonce, TIME: at, PROOF: request_proof(info["secret"], method, route, nonce, at, body)}
    if method != "GET":
        headers["content-type"] = ctype
    conn = http.client.HTTPConnection(address.HOST, info["port"], timeout=CONNECT_S)  # straight to the socket: never through a proxy
    try:
        try:
            conn.connect()
        except OSError:
            raise NoServer("no-answer") from None
        conn.sock.settimeout(reply_s)
        try:
            conn.request(method, route, body=body if method != "GET" else None, headers=headers)
            r = conn.getresponse()
            data = r.read()
        except (OSError, http.client.HTTPException):
            raise NoServer("no-reply") from None
        pulse = r.getheader(PULSE) or ""
        if not hmac.compare_digest((r.getheader(PROOF) or "").encode("latin-1", "replace"),
                                   reply_proof(info["secret"], nonce, r.status, pulse, data).encode("latin-1")):
            raise NoServer("not-spookling")
        return r.status, data, pulse
    finally:
        conn.close()
