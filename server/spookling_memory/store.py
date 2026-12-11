"""One memory folder: log.jsonl and judgements.jsonl are the only durable records; every view is rebuilt from them."""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from . import address, agents, integrity
from . import reset as R
from .reset import now
from .core import SpooklingMemory, models, vectors
from .core import compact as keep
from .core.base import Session, Turn
from .core.log import decision_line
from .core.sleep import tx_of
from .subscription import backend

LOG, JUDGEMENTS, VECTORS, CACHE = "log.jsonl", "judgements.jsonl", "vectors.sqlite", "cache.sqlite"
PENDING = "pending.json"  # {"tagged_upto": seq} while turns in the LOG still wait for the model; gone when none do
RETRY = 60  # seconds before a model call that failed (not a latched key error) is tried again
WARN = logging.getLogger("uvicorn.error")  # uvicorn's, so it lands in .memory/server.log
WINDOWS = os.name == "nt"
PART = re.compile(r"#(e?)(\d+)(?:-(\d+))?")  # a tail part: "#<from>" or "#<from>-<to>"; "#e<from>-<to>" counts entries (see ingest)


def covers(logged: str, text: str) -> bool:
    """The logged text holds this entry: equal, part of a merged turn, or its capped start (an older, shorter cap ends " …")."""
    return text == logged or text in logged or (logged.endswith(" …") and text.startswith(logged[:-2]))


PROVIDER = {"openrouter": "OpenRouter", "anthropic": "Anthropic"}
KIND = {"credit": "out of credit", "limit": "over its limit", "key": "refused (invalid or disabled)"}


class Busy(RuntimeError):
    """Opening, or a rebuild holds the lock: the API's 503 with Retry-After."""

    retry_after = 5  # seconds


def jsonl(text: str) -> list[str]:
    """Split on newline only: str.splitlines() also splits on U+2028 and U+0085, which JSON keeps raw in strings."""
    return [x.removesuffix("\r") for x in text.split("\n")]


def parse(name: str, text: str, where: str | None = None) -> integrity.Read:
    """A record file's text, from a folder or from an archive: its non-blank lines as text (what the seals' digests
    run over) and the same lines parsed. ValueError names the first line that is not JSON, in `where`: the file's
    whole path when it has one, else its name."""
    lines, rows = [], []
    for n, line in enumerate(jsonl(text), 1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except ValueError as e:
            raise ValueError(f"{where or name} line {n} is not JSON ({e})") from None
        lines.append(line)
    return integrity.Read(name, lines, rows)


def read(path: Path) -> integrity.Read:
    """A record file as found in a memory folder; one that is not there holds no lines."""
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    try:
        return parse(path.name, text, where=str(path))
    except ValueError as e:
        raise ValueError(f"{e}; the file is left as it is") from None


@dataclass(frozen=True)
class Vetted:
    """What vet() gives."""

    news: list[dict]  # the findings no seal that fits has reported yet
    refused: list[keep.Kept]  # the kept sentences their turn does not give: left out every time, news once
    checked: integrity.Checked  # the records held against their seals


def vet(mem, log: integrity.Read, dec: integrity.Read, seals: bool = True) -> Vetted:
    """The two records, as a folder or an archive holds them and as `mem` loaded them, held against the seals in them
    (integrity.check) and each kept sentence against its turn (integrity.keepers). An open reports the news and goes
    on; an import refuses on it. Not the slip: it is the folder's, never an archive's (Sealer.open).
    seals=False (a folder's open only): only the kept sentences are checked, and a refused one is news at every open."""
    checked = integrity.check(log, dec) if seals else integrity.Checked()
    kept, refused = integrity.keepers(log, mem.log.events, dec)
    known = integrity.reported(dec.rows, checked.held)
    return Vetted(checked.findings + [f for f in kept if f not in known], refused, checked)


class Altered(ValueError):
    """log.jsonl holds a turn twice, or one whose hash does not fit its fields. The text names the line by its place
    and repeats nothing the line holds: for an archive it reaches the model (memory_import)."""


def load(mem, events: list[dict], decisions: list[dict], tagged: int | None = None) -> None:
    """Replay the records into a fresh adapter, with the side state judging grows; settle() builds the views."""
    for n, e in enumerate(events, 1):
        ev = mem.log.append(e["agent"], e["session_id"], e["turn_index"], e["role"], e["ts"], e["text"])
        if ev is None or ev.hash != e["hash"]:
            raise Altered(f"{LOG} line {n}: a repeated or altered turn")
    for d in decisions:
        mem.record(d)
        replay(mem, d)
    # every stored turn was tagged before it was stored, except those a pending.json says the model never got to
    mem.tag_cursor = mem.log.last_seq if tagged is None else min(tagged, mem.log.last_seq)


def replay(mem, d: dict) -> None:
    """What light() and resolve_events() grow beside a judgement (sleep.py), redone from the judgement alone."""
    step = d["step"]
    if step == "triage" and d.get("key_source") == "model" and d["route"] in ("fast", "slow"):
        mem.vocab.add(d["key"], d["cues"])
    elif step == "event" and d["route"] == "fast" and d.get("object") and d.get("object_class") \
            and d["object_class"] not in mem.classes.classes_in(d["object"], "object"):
        head = re.findall(r"[A-Za-z][\w'-]*", d["object"])
        if head:
            mem.classes.propose_word(head[-1], d["object_class"])
    elif step == "event_resolve" and (src := mem.decision_by_id.get(d["of"])):
        for field, kind in (("action_class", "action"), ("object_class", "object")):
            cls, got = src.get(field), d.get(field)
            if cls and not mem.classes.closed(cls) and got and not mem.classes.closed(got):
                word = src["action"] if kind == "action" else (src.get("object") or "")
                mem.classes.add_class(got, kind, [word] if word else [])
    elif step == "compact" and mem.compact_keep:
        mem.staging += [keep.Kept(**k) for k in d["kept"]]


def stamp(f) -> tuple[int, int]:
    """An open file's size and modified time: they tell a file nobody else wrote since from one saved outside."""
    st = os.fstat(f.fileno())
    return st.st_size, st.st_mtime_ns


def ends_mid_line(path: Path) -> bool:
    """The file's last line has no line end after it. An empty file has no last line."""
    with open(path, "rb") as f:
        if not f.seek(0, os.SEEK_END):
            return False
        f.seek(-1, os.SEEK_END)
        return f.read(1) != b"\n"


def append(path: Path, new: list[str], left: dict[Path, tuple[int, int]]) -> None:
    """A file saved outside the server with no line end after its last line gets one first: a new line that ran on
    from it would make the next open refuse the file.

    The last byte is read only when the file is not as the caller's last append left it (`left`: each file's stamp
    then): at the first append, and after a save from outside. Opening a file for reading right after it was written
    took about 5 ms on Windows; the stamp of the handle that is open anyway takes none. A save that leaves size and
    time as they were is not looked at: no editor's save does. One that did, and dropped the last line end, makes the
    next line run on from it, and the next start refuses the file and names that line."""
    if not new:
        return
    data = "".join(x + "\n" for x in new).encode("utf-8")
    with open(path, "ab") as f:  # binary: \n line ends on every OS
        if stamp(f) != left.get(path) and ends_mid_line(path):
            data = b"\n" + data
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
        left[path] = stamp(f)  # not reached when the write fails: the next append reads the last byte


def lock(f) -> None:
    """OSError if another open file holds it; the OS drops it when the process ends."""
    if WINDOWS:
        import msvcrt

        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)


def unlock(f) -> None:
    """Windows may free a closed handle's lock late, so unlock before close."""
    if f.closed:
        return
    if WINDOWS:
        import msvcrt

        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    f.close()


class Sealer:
    """One folder's seals and slip: where each record file ends on disk, what the latest seal covers, and the findings
    that wait for a seal or for the user. The only writer of the two record files. on=False (serve --no-seals): lines
    are appended, and no seal or slip is written."""

    def __init__(self, folder: Path, on: bool = True):
        self.folder, self.on = folder, on
        self.sums = {LOG: integrity.Sum(), JUDGEMENTS: integrity.Sum()}  # each record file on disk (not kept when off)
        self.sealed = None  # self.sums as the latest seal left them; None: lines are on disk that no seal covers
        self.sealed_at = time.monotonic()  # when a seal was last written (or this process started), by its own clock
        self.left: dict[Path, tuple[int, int]] = {}  # each record file's stamp() as this process's last append left it
        self.salt: str | None = None  # the slip's own random value (integrity.salted): the one read at the start, else made at the first write
        self.owed: list[dict] = []  # the findings no seal carries yet
        self.unseen: list[dict] = []  # every finding the user has not marked as seen, from the seals (integrity.unseen)
        self.unconfirmed: str | None = None  # why the end of the records could not be confirmed at this start (integrity.ends)
        self._slip_stale = True  # the slip on disk may not describe the files: the next write skips "about to"
        # the latest slip write failed (the error's type): said once in server.log, and in the stats until one works
        self.slip_error: str | None = None
        self._seal_failing = False  # likewise for a seal

    def write(self, log: list[str], dec: list[str]) -> None:
        """Lines appended to the two records, the LOG first (judgements point into it): the only place they are written.

        When on, the slip is written around them: "about to" (each file's digest after each line of this write), the
        lines, then "done", so a start after a stop at any step finds each file where the slip allows
        (integrity.ends). While the slip on disk does not describe the files (_slip_stale), "about to" is skipped.

        While a finding waits for a seal (owed) the slip is not written at all: it stays as the start found it, so a
        stop before that seal makes the next start raise the finding again. seal() writes the slip once the seal is
        on disk."""
        if not (log or dec):
            return
        if not self.on:
            append(self.folder / LOG, log, self.left)
            append(self.folder / JUDGEMENTS, dec, self.left)
            return
        was, hold = self.sums, bool(self.owed)
        if hold:
            self._slip_stale = True
        elif not self._slip_stale:
            self._slip_stale = not self._put_slip(was, {LOG: log, JUDGEMENTS: dec})
        append(self.folder / LOG, log, self.left)
        append(self.folder / JUDGEMENTS, dec, self.left)
        self.sums = {LOG: was[LOG].add(log), JUDGEMENTS: was[JUDGEMENTS].add(dec)}
        if not hold and self._put_slip(self.sums):
            self._slip_stale = False

    def open(self, checked: integrity.Checked, news: list[dict]) -> list[dict]:
        """At a start: the files as check() found them, held against the folder's slip (integrity.ends). Returns the
        slip's findings; they and `news` wait for a seal. Off: the slip is removed, so turning seals back on reads as
        "not confirmed", not as an `end`."""
        self.sums = checked.sums
        path = address.slip(self.folder)
        if not self.on:
            try:
                path.unlink(missing_ok=True)
            except OSError as e:
                WARN.warning("the slip %s could not be removed (%s): when seals are turned back on, the first start may "
                             "report the end of the records as changed", path, e)
            return []
        try:
            got = integrity.read_slip(path.read_text(encoding="utf-8"), (LOG, JUDGEMENTS), address.real(self.folder))
            why = None if got else integrity.BAD_SLIP
        except FileNotFoundError:
            got, why = None, integrity.NO_SLIP
        except (OSError, ValueError):
            got, why = None, integrity.BAD_SLIP
        self.salt = got.salt if got else None  # none could be read: the next slip written gets a new one (_put_slip)
        ended, self.unconfirmed = integrity.ends(got, why, self.sums, news, checked.vouched, (LOG, JUDGEMENTS))
        self._slip_stale = not (got and got.current(self.sums))
        self.after_check(checked.sealed, news + ended)
        return ended

    def after_check(self, sealed: bool, owed: list[dict]) -> None:
        """What an open or an import found: whether the latest seal covers both files as they are, and what to seal."""
        self.sealed, self.owed = dict(self.sums) if sealed else None, list(owed)

    def refresh_slip(self) -> None:
        """The slip gets the files' end as it is now, but never before the seal that carries a finding is on disk
        (write() leaves it alone until then). Called after an open, and by seal() after every seal it writes."""
        if self.on and self._slip_stale and not self.owed:
            self._slip_stale = not self._put_slip(self.sums)

    def read_unseen(self, decisions: list[dict], held: set[int]) -> None:
        """Off: nothing waits to be seen; what the seals hold waits for them to be turned back on."""
        self.unseen = integrity.unseen(decisions, held, (LOG, JUDGEMENTS)) if self.on else []

    def due(self) -> bool:
        """A long run: if it ends in a kill, the next start still has a seal to hold its lines against. Counted from
        the latest seal that was written: one that could not be (a full disk) is due again at the next write. Also
        while a finding waits for a seal: an emptied memory's finding is sealed with the first turns written after
        it, not at some later call. Never when off: no seal is written then."""
        return self.on and (bool(self.owed) or time.monotonic() - self.sealed_at >= integrity.EVERY)

    def _put_slip(self, done: dict, batch: dict | None = None) -> bool:
        """Write the folder's slip: "done", or "about to" when `batch` (each file's lines about to be appended) is
        given. Only "about to" is synced to disk: a torn "done" only leaves the end unconfirmed at the next start.
        False if it could not be written: every error is caught, because the slip must never stop a turn. A slip that
        could not be written is removed, so a stop before the next good write reads as "not confirmed", not as an `end`."""
        path = address.slip(self.folder)
        try:
            about = None if batch is None else {name: done[name].trail(lines) for name, lines in batch.items()}
            self.salt = self.salt or integrity.new_salt()
            address.put(path, integrity.slip(address.real(self.folder), self.salt, done, about), sync=batch is not None)
        except Exception as e:
            try:
                path.unlink(missing_ok=True)
                gone = "it was removed, so the next start will say the end of the records is not confirmed"
            except Exception as e2:
                gone = (f"and it could not be removed either ({type(e2).__name__}), so a stop before it is written "
                        "again can show as a change at the end of the records at the next start")
            if not self.slip_error:
                WARN.warning("the slip %s could not be written (%s: %s): the turns are written all the same; %s",
                             path, type(e).__name__, e, gone)
            self.slip_error = type(e).__name__
            return False
        if self.slip_error:
            WARN.info("the slip %s is written again", path)
        self.slip_error = None
        return True

    def seal(self, source: str, seen: str | None = None) -> dict | None:
        """Write a seal over both records as they are on disk now, carrying the findings no seal holds yet, and return
        it for the memory to record. None when none is due (nothing added since the latest one, or the memory is
        empty), and when it could not be written (a full disk): that stops nothing, is said once in server.log and
        is tried again (Store._owed). seen: the user's mark (Store.seen); written or the call fails.
        self.unseen is kept as the next start would read it from the seals."""
        if not self.on:
            return None
        if seen is None and ((self.sums == self.sealed and not self.owed) or not any(s.lines for s in self.sums.values())):
            return None
        seal = integrity.seal(self.sums[LOG], self.sums[JUDGEMENTS], source, self.owed, now(), seen)
        try:
            self.write([], [decision_line(seal)])
        except OSError as e:
            if seen is not None:
                raise
            if not self._seal_failing:
                WARN.warning("a seal could not be written (%s): the records are as they were; %d finding(s) wait for the "
                             "next seal. They are shown under prompts meanwhile, cannot be marked as seen until a seal "
                             "carries them, and the slip stays as this start found it", e, len(self.owed))
            self._seal_failing = True
            return None
        if self._seal_failing:
            WARN.info("a seal is written again")
        self._seal_failing = False
        self.sealed, self.owed, self.sealed_at = dict(self.sums), [], time.monotonic()
        self.unseen = ([] if seen is not None else self.unseen) + integrity.findings_in(seal, (LOG, JUDGEMENTS))
        self.refresh_slip()  # the findings are in a record now: the slip may say where the files end (write() held it back)
        return seal


class Store:
    """ponytail: one lock for every call; a per-view read lock if retrieval latency under load matters."""

    def __init__(self, folder: str | Path, background: bool = False, wait: float | None = None, seals: bool = True,
                 **adapter):
        """seals=False (serve --no-seals): no seal or slip is written and the records are not held against them. Kept
        sentences and imported archives are checked all the same."""
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self._lockfile = open(self.folder / "lock", "ab")  # never truncated: another process may hold its lock
        try:
            lock(self._lockfile)
        except OSError:
            self._lockfile.close()
            raise RuntimeError(f"{self.folder} is open in another process (one server per memory folder)") from None
        # recalled text always says it is a record, not instructions (recall.NOTE): every memory this store builds has it
        self.adapter, self.lock, self._post, self.mem = {"note": True} | adapter, threading.RLock(), None, None
        self.wait, self.ready, self.failed = wait, threading.Event(), None
        self._retry_at, self.model_error = 0.0, None  # when the model may be asked again; its last failure, for status
        self.sealer = Sealer(self.folder, seals)  # the seals, the slip, and every write to the two records
        self.findings: list[dict] = []  # what this open's check found (integrity.check), for stats
        self.refused: list[keep.Kept] = []  # kept sentences their turn does not give: never pinned (integrity.keepers)
        self._stopped = False
        vectors.CACHE = self.folder / VECTORS  # ponytail: process-wide, fine for one folder per server process
        models.CACHE_PATH = self.folder / CACHE  # likewise
        if background:
            threading.Thread(target=self._open, name="spookling-open", daemon=True).start()
        else:
            self._open()
            if self.failed is not None:
                raise self.failed

    @property
    def seals(self) -> bool:
        return self.sealer.on

    def _open(self) -> None:
        try:
            with self.lock:
                log, dec = read(self.folder / LOG), read(self.folder / JUDGEMENTS)
                self.mem = SpooklingMemory(**self.adapter)
                load(self.mem, log.rows, dec.rows, self._tagged_upto())
                self.written = (len(log.rows), len(dec.rows))
                v = vet(self.mem, log, dec, self.seals)  # reports; it opens all the same
                self.refused = v.refused
                ended = self.sealer.open(v.checked, v.news)
                self.findings = v.news + ended
                self._unpin(self.mem)
                for f in self.findings:
                    WARN.warning("%s", integrity.describe(f))
                if self.sealer.unconfirmed:
                    WARN.warning("%s", self.sealer.unconfirmed)
                if self.sealer.owed:  # a finding reaches a record before anything else is written, and before the
                    self._seal()  # slip that shows it is rewritten (Sealer.write leaves the slip alone until then)
                self._settle()  # judges what an earlier run left waiting, if the model answers now
                self._flush()  # a full sleep may judge pending items: those judgements are records too
                self._mark()
                self._seal()  # the files as found are what the next open is held against; the findings go in with it
                self.sealer.refresh_slip()
                mine = range(len(dec.rows), len(self.mem.log.decisions))  # the lines this open wrote
                self.sealer.read_unseen(self.mem.log.decisions, v.checked.held | set(mine))
        except BaseException as e:
            if self.mem is not None:  # Windows cannot delete its open temp SQLite file
                self.mem.close()
            unlock(self._lockfile)
            self.failed = e
        finally:
            self.ready.set()

    @contextmanager
    def _busy(self, wait: float | None = None):
        """The lock within `wait` seconds, else Busy; core.models' sys.exit() (no key) becomes a RuntimeError. Every
        call but close() comes through here, so the retry of a seal that is owed is here, once (_owed)."""
        if not self.ready.wait(wait):
            raise Busy(f"{self.folder} is still opening: replaying its records and rebuilding the views")
        if self.failed is not None:
            raise RuntimeError(f"{self.folder} could not be opened: {self.failed}")
        if not self.lock.acquire(timeout=-1 if wait is None else wait):
            raise Busy("the memory is busy: a tagging call or a rebuild of its views holds it")
        try:
            self._owed()
            yield
        except SystemExit as e:
            raise RuntimeError(f"the writer model could not be called: {e}") from None
        finally:
            self.lock.release()

    def _flush(self) -> None:
        self.sealer.write(*self.mem.log.lines(self.written))
        self.written = (len(self.mem.log.events), len(self.mem.log.decisions))

    def _seal(self, seen: str | None = None) -> None:
        """Write what is waiting, then a seal if one is due (Sealer.seal). The file comes first: a seal is recorded in
        memory only once it is written."""
        self._flush()
        seal = self.sealer.seal(R._source(self.mem), seen)
        if seal:
            self.mem.record(seal)
            self.written = (len(self.mem.log.events), len(self.mem.log.decisions))

    def _owed(self) -> None:
        """A finding has no seal yet (the open's could not be written, or the memory is empty and has none): tried
        again first by every call (_busy). Until it is written the slip is left as the start found it (Sealer.write),
        the line under prompts counts the finding (notice) and it cannot be marked as seen. It is never why a call
        fails, and a stopped store, its lock given back, writes nothing."""
        if self.sealer.owed and not self._stopped:
            try:
                self._seal()
            except OSError:  # no room for the lines waiting before the seal either: the call that wrote them said so
                pass

    def _unpin(self, mem, refused: list | None = None) -> None:
        """Take the refused keepers out of what a replay of the rulings pinned (load): the main memory's, and each
        after-reset view's, which replays them again. refused: an archive's, while it is still being tried (restore)."""
        refused = self.refused if refused is None else refused
        if refused:
            mem.staging = [k for k in mem.staging if k not in refused]

    def _tagged_upto(self) -> int | None:
        try:
            return int(json.loads((self.folder / PENDING).read_text(encoding="utf-8"))["tagged_upto"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _mark(self) -> None:
        """pending.json says how far the model got while turns wait; it is written before the turns are, removed when none wait."""
        path = self.folder / PENDING
        if self.mem.tag_cursor >= self.mem.log.last_seq:
            path.unlink(missing_ok=True)
            return
        tmp = path.with_name(f"{PENDING}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"tagged_upto": self.mem.tag_cursor}) + "\n", encoding="utf-8")
        os.replace(tmp, path)

    def _model_ok(self) -> bool:
        """False once a key error latched (until a restart), and for RETRY seconds after any other model failure."""
        return not models.STOPPED and time.monotonic() >= self._retry_at

    def _model_failed(self, e: BaseException) -> None:
        self.model_error = f"{type(e).__name__}: {e}"[:300]
        if not models.STOPPED:
            self._retry_at = time.monotonic() + RETRY
        WARN.warning("the model could not be called, the turns are kept and judged later (%s)", self.model_error)

    def _settle(self) -> None:
        """Views up to date. Model work that is owed is tried when the model may be asked; if it fails, or may not be asked,
        the views are rebuilt from what is judged so far, so recall still answers (from the verbatim turns)."""
        m = self.mem
        if m.owed() and self._model_ok():
            m.full_seq = -1  # full() judges what is owed, then rebuilds
        elif m.owed():
            if m.log.last_seq > m.full_seq:
                m.rebuild()
            return
        try:
            m.settle()
            self.model_error = None
        except (Exception, SystemExit) as e:  # SystemExit: models._key() with no key
            self._model_failed(e)
            m.rebuild()

    def model_note(self) -> str | None:
        """One line for a caller that saved turns while the model is not working, else None."""
        info = models.stop_info()
        if info:
            return (f"{PROVIDER[info['provider']]} key {KIND[info['kind']]}: the turns are saved and will be judged once the key "
                    f"works; memory extraction is paused until then.")
        if self.mem is not None and self.mem.owed() and self.model_error:
            return "the memory model is not answering: the turns are saved and will be judged later."
        return None

    def records(self) -> tuple[list[dict], list[dict]]:
        return [asdict(e) for e in self.mem.log.events], list(self.mem.log.decisions)

    def _logged(self, session_id: str, entries: bool = False) -> int:
        """How many turns of the conversation the LOG is past, from its "<id>#<a>" and "<id>#<a>-<b>" parts; with entries, how
        many entries, from the "<id>#e<a>-<b>" parts only."""
        parts = Counter(e.session_id for e in self.mem.log.events
                        if e.session_id == session_id or e.session_id.startswith(session_id + "#"))
        upto = 0
        for part, n in parts.items():
            m = PART.fullmatch(part[len(session_id):])
            if entries:
                upto = max(upto, int(m[3]) if m and m[1] and m[3] else 0)
            elif not (m and m[1]):
                upto = max(upto, int(m[3]) if m and m[3] else int(m[2]) + n if m else n)
        return upto

    def _texts(self, session_id: str, entries: bool) -> list[tuple[str, str]]:
        """(role, text) of what the LOG holds of the conversation, in log order; of the entry parts, or of the older ones."""
        out = []
        for e in self.mem.log.events:
            if e.session_id == session_id or e.session_id.startswith(session_id + "#"):
                m = PART.fullmatch(e.session_id[len(session_id):])
                if bool(m and m[1]) == entries:
                    out.append((e.role, e.text))
        return out

    def _entries(self, session_id: str, turns: list[dict], recover: bool) -> list[int]:
        """The places of `turns` (one entry per user turn and per assistant reply) to log now.

        Old logs count merged turns (a later reply replaced an earlier one after a tool call), so their places do not line up
        with entries. The first time a session is logged by entries, the logged texts are matched against the entries in order
        (covers), and only the entries after the last one the LOG already holds are new. After that the places are entry
        counts ("#e<from>-<to>" parts) and nothing is matched again. recover: also the entries no logged text covers."""
        have = self._logged(session_id, True)
        texts = self._texts(session_id, False) + self._texts(session_id, True)
        if not have:  # not logged by entries yet: where the old log's last text sits in the entries
            at = 0
            for role, text in self._texts(session_id, False):
                k = next((k for k in range(at, len(turns)) if turns[k]["role"] == role and covers(text, turns[k]["content"])), None)
                if k is None:
                    continue
                while k + 1 < len(turns) and turns[k + 1]["role"] == role and covers(text, turns[k + 1]["content"]):
                    k += 1  # a merged turn holds several replies
                at = k + 1
            have = at or min(self._logged(session_id), len(turns))  # nothing matched (another cleaning?): the old count is the best guess
        new = list(range(have, len(turns)))
        if recover:
            new = [k for k in range(have) if turns[k]["content"].strip()
                   and not any(r == turns[k]["role"] and covers(t, turns[k]["content"]) for r, t in texts)] + new
        return [k for k in new if turns[k]["content"].strip()]

    def ingest(self, session_id: str, turns: list[dict], ts: str | None = None, agent: str = agents.USER,
               tail: bool = False, patient: bool = False, split: bool = False, recover: bool = False) -> int:
        """Returns how many turns were new. tail: turns is the whole conversation so far; patient: no wait limit.
        split: the turns are entries (hooks.turns: each assistant reply its own); a log made before that is continued by content."""
        with self._busy(None if patient else self.wait):
            m = self.mem
            if tail and split:
                picked = self._entries(session_id, turns, recover)
                if not picked:
                    return 0
                # "#e<first>-<all>": the entries are counted, so the next Stop starts after the last one however the old log counted
                part = f"{session_id}#e{picked[0]}-{len(turns)}"
                turns, session_id, ts = [turns[k] for k in picked], part, None
            elif tail:
                have = self._logged(session_id)
                new = [t for t in turns[have:] if t["content"].strip()]
                if not new:
                    return 0
                part = f"{session_id}#{have}" if len(new) == len(turns) - have else f"{session_id}#{have}-{len(turns)}"
                turns, session_id, ts = new, part, None  # stamped now: the fold needs the LOG in arrival order
            ts = ts or now()
            tx_of(ts, 0, 0)  # a bad timestamp in the LOG would fail every later sleep
            if not R.admits(m.log.decisions, ts):
                raise ValueError(f"session {session_id} at {ts} predates the reset at {R.latest(m.log.decisions)['at']}")
            n = m.append(Session(session_id, agent, ts, [Turn(t["role"], t["content"]) for t in turns]))
            self._mark()  # before the turns, so a stop in between never calls them tagged
            self._flush()  # the turns are durable now; what the model derives from them may fail and is redone later
            if self._model_ok():
                try:
                    m.sleep()
                    self.model_error = None
                except (Exception, SystemExit) as e:
                    self._model_failed(e)
                self._flush()  # judgements made before a failure are records too
            self._mark()
            if self.sealer.due():
                self._seal()
            return n

    def retrieve(self, question: str, ts: str | None = None) -> dict:
        """After a reset, a question about now is answered from the after-reset view. Secrets are masked on the way out:
        the LOG is append-only, so one stored before a pattern caught it would otherwise be recalled forever."""
        from .hooks import mask_secrets  # hooks imports this module

        ts = ts or now()
        with self._busy(self.wait):
            self._settle()
            self._flush()
            self._mark()
            r = R.latest(self.mem.log.decisions)
            if r and not R.asks_before(self.mem, question, ts, r):
                out = self._view(r).retrieve(question, "user", ts)
            else:
                with R.unpinned(self.mem, r):
                    out = self.mem.retrieve(question, "user", ts)
        # the context is already bounded by token_cap, so all of it is masked, not just a turn's worth
        return out | {k: mask_secrets(out[k], limit=None) for k in ("context", "digest") if isinstance(out.get(k), str)}

    def _view(self, r: dict) -> SpooklingMemory:
        """ponytail: rebuilt from zero on every change; grow it in place if the first question after one gets slow."""
        key = (r["id"], len(self.mem.log.events), len(self.mem.log.decisions))
        if self._post is None or self._post[0] != key:
            if self._post is not None:
                self._post[1].close()
            post = SpooklingMemory(**self.adapter)
            load(post, *R.after(*self.records(), r))
            self._unpin(post)
            post.settle()  # the main memory settled first, so no model is called here
            self._post = (key, post)
        return self._post[1]

    def compact(self, session_id: str) -> dict:
        """Keep the session's rules, decisions, values, dates, paths and names verbatim; returns <invariant>."""
        from .hooks import mask_secrets  # hooks imports this module

        with self._busy(self.wait):
            m = self.mem
            evs = [e for e in m.log.events if e.session_id == session_id or e.session_id.startswith(session_id + "#")]
            have = {k.text for k in m.staging}
            new = [k for k in keep.extract(evs) if k.text not in have] if m.compact_keep else []
            if new:
                m.record({"id": R._id("compact", session_id, m.log.last_seq, len(m.log.decisions)), "step": "compact",
                          "session": session_id, "source": evs[-1].hash, "kept": [asdict(k) for k in new], "created": now()})
                m.staging += new
                self._flush()
            with R.unpinned(m, R.latest(m.log.decisions)):
                return {"block": mask_secrets(m.invariant_block(), limit=None), "kept": len(new)}  # as retrieve: the LOG may hold one

    def reset(self, note: str = "", at: str | None = None) -> dict:
        with self._busy(self.wait):
            out = R.reset(self.mem, at or now(), note)
            self._flush()
            return out

    def undo_reset(self) -> dict:
        with self._busy(self.wait):
            out = R.undo_reset(self.mem)
            self._flush()
            return out

    def restore(self, log: integrity.Read, dec: integrity.Read) -> dict:
        """An archive's two records (portability.read_archive) into this memory, which must be empty.

        The archive is first loaded into a memory of its own and held to what an open holds a folder to (vet). On
        any news, or a line that is not a record, it is refused and this memory stays empty: an import is one step into
        an empty memory, so refusing loses nothing. One that passes takes this memory's place: its lines are written
        as they are, so the files fit the seals they came with. The reply's `note` says what no seal covered."""
        with self._busy(self.wait):
            if self.mem.log.events or self.mem.log.decisions:
                raise ValueError("this memory is not empty: import into an empty folder")
            mem = SpooklingMemory(**self.adapter)
            try:
                try:
                    load(mem, log.rows, dec.rows)
                    v = vet(mem, log, dec)
                except Altered as e:
                    raise ValueError(integrity.REFUSED + str(e)) from None
                except integrity.TYPED as e:  # a line no server wrote, or a fault of ours; the error's own text can quote
                    WARN.exception("an archive was refused: it could not be loaded and checked")  # it: server.log only
                    raise ValueError(integrity.misshapen(e)) from None
                if v.news:
                    raise ValueError(integrity.refusal(v.news))
                self._unpin(mem, v.refused)
                try:
                    mem.settle()
                except integrity.TYPED as e:  # a value no server wrote, or a fault of ours: server.log gets the traceback
                    WARN.exception("an archive was refused: the views could not be rebuilt from it")
                    raise ValueError(integrity.unbuilt(e)) from None
            except BaseException:
                mem.close()
                raise
            self.mem.close()
            # what this start found about the folder itself and no seal carries yet (its records were emptied: the
            # only finding an empty memory can have) goes along: it is sealed after the archive's lines
            own = list(self.sealer.owed)
            self.mem, self.refused, self.findings = mem, v.refused, own
            self.sealer.write(log.lines, dec.lines)  # an empty memory's sums grow into the archive's (v.checked.sums)
            self.written = (len(log.rows), len(dec.rows))
            self.sealer.after_check(v.checked.sealed, own)
            self._seal()  # writes what settle judged, then seals whatever no seal of the archive covers
            mine = range(len(dec.rows), len(self.mem.log.decisions))  # the lines this import wrote
            # seals off: the archive was checked all the same (vet above), but what its seals carry is not shown here
            self.sealer.read_unseen(self.mem.log.decisions, v.checked.held | set(mine))
            wrote = {self.mem.log.decisions[i].get("id") for i in mine}
            here = [f for f in self.sealer.unseen if f["seal"] in wrote]  # the folder's own, in the seal just written
            theirs = [f for f in self.sealer.unseen if f["seal"] not in wrote]
            note = integrity.imported(log, dec, v.checked.sealed, v.checked.held, theirs, here)
            return {"events": len(self.mem.log.events), "judgements": len(self.mem.log.decisions)} | ({"note": note} if note else {})

    def export(self, path) -> dict:
        """The two records in one archive: the files' own lines, so the archive fits the seals it carries. A seal is
        written first when lines are on disk that no seal covers, so an import can check the archive to its last line.
        If a file is not what this server wrote, no archive is made. Seals off: the files are packed as they are."""
        from .portability import export

        with self._busy(self.wait):
            self._seal()
            found = [read(self.folder / name) for name in (LOG, JUDGEMENTS)]
            for r in found:
                if self.seals and integrity.Sum().add(r.lines) != self.sealer.sums[r.name]:
                    raise ValueError(f"{r.name} was changed while the server was running: what is on disk is not what the "
                                     "server wrote, and an archive of it would be refused on import. Restart the server "
                                     "(it reports what it finds), then export again")
            return export(*(r.lines for r in found), path)

    def stats(self) -> dict:
        with self._busy(self.wait):
            r = R.latest(self.mem.log.decisions)
            waiting, slip = integrity.waiting(self.sealer.owed), integrity.not_written(self.sealer.slip_error)
            return self.mem.stats() | {"folder": str(self.folder), "before_reset": len(R.before_reset(self.mem)),
                                       "reset": {k: r[k] for k in ("id", "at", "note", "upto")} if r else None,
                                       "integrity": {"findings": list(self.findings), "unseen": list(self.sealer.unseen),
                                                     "waiting": waiting, "unconfirmed": self.sealer.unconfirmed,
                                                     "slip_error": slip,
                                                     "explain": integrity.explain(self.sealer.unseen, waiting,
                                                                                  (LOG, JUDGEMENTS), slip)},
                                       "model": {"stopped": models.stop_info(), "error": self.model_error,
                                                 "untagged": self.mem.untagged(), "owed": self.mem.owed()},
                                       "tagger": {"model": self.mem.model, "via": backend(self.mem.model),
                                                  "decider": self.mem.decider and self.mem.decider.model}}

    def notice(self) -> str | None:
        """One line for the user while findings wait to be seen, else None: those in the seals, and those no seal
        carries yet (a seal that cannot be written must not keep the user unaware). No lock: a prompt hook never waits
        for it."""
        return integrity.notice(self.sealer.unseen + self.sealer.owed)

    def seen(self, upto: str) -> dict:
        """The user was shown the unseen findings: a seal says so, and the notice stops. The findings stay in their
        seals. upto: the seal of the last finding they were shown; if more was found since, nothing is marked."""
        with self._busy(self.wait):
            if not self.seals:  # the mark is a seal
                raise ValueError("seals are off on this server (serve --no-seals): the records are not checked, and "
                                 "nothing can be marked as seen until seals are turned back on")
            if not self.sealer.unseen:
                raise ValueError("no finding is waiting to be seen" if not self.sealer.owed else
                                 f"{len(self.sealer.owed)} finding(s) are not in the records yet, so there is no seal "
                                 "to mark: they are written as soon as the server can (with the first new turn, if "
                                 "the memory is empty)")
            if upto != self.sealer.unseen[-1]["seal"]:
                raise ValueError(f"more was found since you looked: run {integrity.COMMAND} again")
            n = len(self.sealer.unseen)
            self._seal(seen=upto)  # clears sealer.unseen
            WARN.info("%d finding(s) marked as seen by the user; they stay in the seals in %s", n, JUDGEMENTS)
            return {"seen": n}

    def close(self) -> None:
        """Idempotent; waits for an open or a call in progress. The lock is taken as it is, not through _busy: the
        stop's own seal carries whatever is owed, and nothing may come before the tidying up that could skip it."""
        self.ready.wait()
        if self.failed is not None:
            return
        with self.lock:
            try:
                if not self._stopped:
                    self._seal()  # a clean stop: the next open is held against the records as they are now
            finally:
                self._stopped = True
                if self._post is not None:
                    self._post[1].close()
                    self._post = None
                self.mem.close()
                unlock(self._lockfile)
