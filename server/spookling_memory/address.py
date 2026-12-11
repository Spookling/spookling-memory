"""Where this server listens, and the secret that proves it is this server: ~/.spookling/servers/<id>.json.

One file per memory folder, written at start and removed at a clean stop. Callers (hooks, MCP, CLI) read it instead of
assuming a port, so a program that merely holds the usual port is never spoken to. The file is private to the user, as
the login token beside it is: whoever can read it can also read the memory itself.

While it runs, the server looks at its own file every PERIOD_S (Watch): a file that is gone or changed is put back and
reported. That is detection, not prevention: a program running as this user can change the file again, or stop the
server first."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

VERSION = 1
WIN = os.name == "nt"
HOST, PORT = "127.0.0.1", 7447  # the port a server asks for first: never how a caller finds one (it reads the file)
BOOT_SLACK = 60  # seconds of clock drift allowed when asking "was this file written before the last boot?"
SECRET_RE = re.compile(r"[0-9a-f]{64}")
PERIOD_S = 60  # how often a running server looks at its own address file, and confirms it (`seen`)
KEPT = 5  # how many findings about the file /v1/stats keeps


def home() -> Path:
    """Spookling's own folder in the user's home: address files, slips, the login."""
    return Path.home() / ".spookling"


def root() -> Path:
    return home() / "servers"


def slip(folder) -> Path:
    """Where a memory folder's slip is (integrity.Slip): outside the folder, so a folder replaced whole does not
    bring its own. Unlike the address file it stays after a clean stop."""
    return home() / "slips" / f"{ident(folder)}.json"


def real(folder) -> str:
    """One spelling per folder: links and short names resolved, and Windows' case folded."""
    return os.path.normcase(os.path.realpath(folder))


def ident(folder) -> str:
    return hashlib.sha256(real(folder).encode("utf-8")).hexdigest()[:32]


def path(folder) -> Path:
    return root() / f"{ident(folder)}.json"


def bind(host: str, port: int) -> socket.socket:
    """`port`, or a free one when another program holds it, and already listening: the address file is written next,
    and a caller that reads it must not be refused (its connection waits in the backlog until uvicorn serves it).
    Never shared: Windows would let a second program bind a port opened with SO_REUSEADDR."""
    for want in (port, 0):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE if WIN else socket.SO_REUSEADDR, 1)
            s.bind((host, want))
            s.listen()
            return s
        except OSError:
            s.close()
            if want == 0:
                raise
    raise AssertionError("unreachable")


def write(folder, port: int, model_ingest: bool = False) -> dict:
    """A new secret each start. `model_ingest`: this server was started with --model-ingest, which is how the MCP
    process learns whether to offer its write tool without asking the server."""
    info = {"v": VERSION, "port": port, "pid": os.getpid(), "secret": secrets.token_hex(32),
            "started": time.time(), "folder": real(folder), "model_ingest": model_ingest}
    put(path(folder), info)
    return info


def model_ingest(info: dict | None) -> bool:
    """Does this address file say its server was started with --model-ingest? No file: no."""
    return bool(info and info.get("model_ingest") is True)


def put(dest: Path, info: dict, sync: bool = True) -> None:
    """Whole or absent to a reader (temp file, then replace); 0600 in a 0700 folder. sync=False: the temp file is not
    flushed to disk first (a slip's "done": a torn one only means the end is not confirmed at the next start)."""
    for d in (dest.parent.parent, dest.parent):
        if not d.exists():
            d.mkdir(parents=True, mode=0o700)
    if not WIN:
        os.chmod(dest.parent, 0o700)
    tmp = dest.with_name(f"{dest.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(info, f)
        if sync:
            f.flush()
            os.fsync(f.fileno())
    try:
        os.replace(tmp, dest)
    except OSError:  # on Windows: a reader holds the file open just now
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def read(folder) -> dict | None:
    try:
        info = json.loads(path(folder).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return info if isinstance(info, dict) else None


# ---- the reading side, for callers in Python (the MCP tools): the same rules as hooks/local.cjs, which
# cli/test/local.test.js and server/tests/test_client.py both spell out.

def load(file: Path) -> dict | None:
    """A file worth believing: ours alone to write (off Windows, where the user profile is private by its own rules), and whole."""
    try:
        if not WIN:
            st = file.stat()
            if st.st_uid != os.getuid() or st.st_mode & 0o022:
                return None
        i = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    ok = (isinstance(i, dict) and i.get("v") == VERSION and type(i.get("port")) is int and 0 < i["port"] < 65536
          and type(i.get("pid")) is int and i["pid"] > 0 and isinstance(i.get("secret"), str)
          and SECRET_RE.fullmatch(i["secret"]) and isinstance(i.get("folder"), str))
    return i if ok else None


def running(pid: int) -> bool:
    if WIN:  # os.kill(pid, 0) on Windows ends the process: ask for its exit code instead
        import ctypes
        k = ctypes.windll.kernel32
        k.OpenProcess.restype = ctypes.c_void_p
        h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(k.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            k.CloseHandle(ctypes.c_void_p(h))
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


_booted: list[float | None] = []  # when this machine booted (epoch seconds): asked once a process


def booted() -> float | None:
    """None where it cannot be told: then only the pid says whether a server is there."""
    if not _booted:
        at = None
        try:
            if WIN:
                import ctypes
                tick = ctypes.windll.kernel32.GetTickCount64
                tick.restype = ctypes.c_ulonglong
                at = time.time() - tick() / 1000
            elif sys.platform == "darwin":
                out = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True, text=True, timeout=5).stdout
                at = float(re.search(r"sec = (\d+)", out).group(1))  # "{ sec = 1700000000, usec = 0 } Tue Nov ..."
            else:
                at = time.time() - time.clock_gettime(time.CLOCK_BOOTTIME)
        except Exception:  # an OS without these: no boot time
            at = None
        _booted.append(at)
    return _booted[0]


def live(i: dict | None) -> bool:
    """A running pid, and a file from this boot: a reboot ends every server but leaves its file, and pids come round
    again. `seen` is the server confirming its file later on."""
    if not i or not running(i["pid"]):
        return False
    at = booted()
    last = max(float(i.get("started") or 0), float(i.get("seen") or 0))
    return at is None or last >= at - BOOT_SLACK


def find(folder=None) -> dict | None:
    """The address of the server for this memory folder, else of the user's one running server (as when every project
    shared the server on the usual port), else None. Only live servers."""
    try:
        own = load(path(folder)) if folder else None
        if live(own):
            return own
        every = [i for i in (load(f) for f in sorted(root().glob("*.json"))) if live(i)]
        for i in every if folder else ():  # the folder spelled another way
            try:
                if os.path.samefile(i["folder"], folder):
                    return i
            except OSError:
                pass
        return every[0] if len(every) == 1 else next((i for i in every if i["port"] == PORT), None)
    except OSError:
        return None


def remove(folder, secret: str) -> None:
    """Only this server's own file: a newer server for the folder may have written its own since."""
    info = read(folder)
    if info and info.get("secret") == secret:
        try:
            path(folder).unlink()
        except OSError:
            pass


class Watch:
    """A running server's eye on its own address file. Every look (check) reads the file: if it is gone, or is not
    what this server wrote, the server's own file is put back and the finding is said in three places: server.log,
    /v1/stats (so `spookling status` shows it) and, once, the next prompt. Each look also confirms the file (`seen`),
    so a caller can tell a live server from a file left behind.
    before: the file that was there when this server started. One that names another running program is a finding too:
    this server holds the folder's lock, so that program is not a server for this folder (a killed server whose pid
    another program got since leaves the same trace).
    Nothing here ever holds or prints a secret that is not this server's own, and none is put in a finding."""

    def __init__(self, folder, info: dict, before: dict | None = None, log=None, clock=time.time):
        self.folder, self.info, self.log, self.clock = folder, dict(info), log, clock
        self.alerts: list[dict] = []  # {"at", "what"}, the last KEPT
        self.untold = 0  # findings the user has not been shown yet
        self.closed = False
        self.lock = threading.Lock()
        if before and before.get("pid") != self.info["pid"] and live(before):
            self._found(f"when it started, its address file named another running program (pid {before['pid']}, port "
                        f"{before['port']}), which a killed server can leave behind")

    def _found(self, what: str) -> None:
        at = datetime.fromtimestamp(self.clock(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.alerts = (self.alerts + [{"at": at, "what": what}])[-KEPT:]
        self.untold += 1
        if self.log:
            self.log.warning("%s (%s): this server's own file is back in place", what, path(self.folder))

    def check(self) -> None:
        """One look: is the file still what this server wrote? Put it back if not, and confirm it."""
        with self.lock:
            if self.closed:
                return
            dest, on = path(self.folder), read(self.folder)
            if on is None:
                self._found("its address file was replaced by one that cannot be read" if dest.exists()
                            else "its address file was removed")
            elif on != self.info:
                keys = sorted(k for k in set(on) | set(self.info) if on.get(k) != self.info.get(k))
                self._found(f"its address file was changed by another program ({', '.join(keys)})")
            info = {**self.info, "seen": self.clock()}
            try:
                put(dest, info)
            except OSError as e:  # a reader holds it open (Windows), or the folder cannot be written: the next look tries again
                if self.log:
                    self.log.warning("the address file %s could not be written this time (%s)", dest, e)
                return
            self.info = info

    def run(self, stop: threading.Event, period: float = PERIOD_S) -> None:
        """A look every `period` seconds until `stop` is set: the server's timer thread."""
        while not stop.wait(period):
            try:
                self.check()
            except Exception as e:  # noqa: BLE001  # the watch outlives one bad look
                if self.log:
                    self.log.warning("the address file could not be checked this time (%r)", e)

    def report(self) -> list[dict]:
        """The findings, oldest first: what /v1/stats shows."""
        with self.lock:
            return list(self.alerts)

    def tell(self) -> str | None:
        """One line for the user, once per finding: the next prompt hook shows it. None when there is nothing new."""
        with self.lock:
            if not self.untold:
                return None
            n, what = self.untold, self.alerts[-1]["what"]
            self.untold = 0
        more = f" ({n - 1} more in the log)" if n > 1 else ""
        return (f"Spookling Memory: {what}{more}. The server put its own file back. If that was not you, read "
                ".memory/server.log; spookling status shows it too.")

    def close(self) -> None:
        """A clean stop: no more looks, and this server's file goes (only its own: see remove)."""
        with self.lock:
            self.closed = True
            remove(self.folder, self.info["secret"])
