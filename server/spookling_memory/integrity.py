"""Seals: how an edit made to log.jsonl or judgements.jsonl outside the server shows at the next open.

A seal is a server ruling in judgements.jsonl: how many lines each record file held, their running digest (a hash
chain, kept in memory), and what the check before it found. An open holds the files against the seals in them (check).
A finding is said under every prompt until the user marks it as seen, on a seal that fits the files.

A file cannot vouch for its own last line, so where each one ends is kept outside the folder, in the slip
(address.slip, store.Sealer), and held at open (ends). A start that finds records and no slip to hold them against
says so as a finding: a deleted slip must not pass in silence. Nor must one typed from a seal's numbers, or one copied
from another memory folder, so the slip's digests are mixed with a random value of its own and with the folder's path
(salted); nor two emptied records while the slip remembers lines.
Kept sentences are checked against their turns at every open, seals or not (keepers). An archive is held to the same
checks before it is imported (store.restore).

This shows an edit made by hand or by a tool. It does not stop a program that runs as the user and recomputes the
seals or the slip."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from dataclasses import asdict, dataclass, field
from string import Formatter

from .core import compact as keep
from .core.log import decision_line
from .reset import _id

SEAL = "seal"  # the ruling's step
PARTS = ("log", "judgements")  # a seal's two fields, one per record file
SEEN = "seen"  # a seal's field when the user asked for it: every finding before it was shown to them
EVERY = 3600  # seconds: a server left running seals after a write of turns once its latest seal is this old (store.ingest)
CHANGED, SEQ, SOURCE, KEEPER = "changed", "seq", "source", "keeper"  # a finding's kind
END, LAST = "end", "last"  # a finding's kind, from the slip: the count at the end differs; the count is the same, the last lines are not
# a finding's kind when no slip could be read, about the folder and not one file: no seal fits either; one does
UNSEALED, UNCONFIRMED = "unsealed", "unconfirmed"
EMPTIED = "emptied"  # a finding's kind, about the folder: both records are empty and the slip remembers lines
UNREADABLE = "unreadable"  # the kind given to a finding read back from a seal that check() could not have written
COMPACT = "compact"  # the step of the ruling that holds kept sentences (store.compact)
COMMAND = "spookling check"  # what the user types to see the findings and mark them as seen (cli/src/local.js)
NO_SEALS = "spookling init --no-seals"  # what the user types to turn seals off (cli/src/wizard.js; this server's own flag is serve --no-seals)
REFUSED = "the archive is refused and nothing was loaded: "  # how the refusal of an import starts
DETAILS = ".memory/server.log has the details"  # how a refusal ends when the error's own text is only in the log
# what an import's reply adds (imported): the server's own words, never the archive's
NO_SEAL = ("This archive carries no seal, so its lines could not be verified: it was loaded as it is. An archive made "
           "before Spookling Memory sealed its records looks like this, and so does one whose seals were taken out.")
TAIL = ("The last {log} turn(s) and {judgements} judgement(s) of this archive come after its latest seal and could not "
        "be verified.")
WAITING = ("It carries {n} finding(s) from the memory it was made from that were not marked as seen: run {command} in a "
           "terminal to see them.")
OWN = ("Before this import the memory server had found {n} thing(s) about this folder's own records that were not yet "
       "written down: they are in the records now. Run {command} in a terminal to see them.")
SAYS = {  # one sentence per kind: server.log, a finding's `says`, an import's refusal
    CHANGED: "{file} no longer matches its seal: after line {after}, within the {upto} lines the seal covered, something "
             "was changed, added or removed outside the server",
    SEQ: "{file}: from line {line} on, {lines} line(s) are not numbered in file order (a line was added or removed "
         "outside the server)",
    SOURCE: "{file}: from line {line} on, {lines} judgement(s) point at a turn that is not in the log",
    KEEPER: "{file} line {line}: {sentences} kept sentence(s) left out of the pinned block, because the turn pointed at "
            "does not give that sentence with that kind and day ({inside} of {sentences} are at least words the user said "
            "in that turn)",
    UNREADABLE: "a seal carries a finding the server cannot read: that seal was written or changed outside the server",
    # the two below hold a file against its slip and cannot tell which of the two was changed (a slip brought in from
    # another folder leaves the file as the server wrote it): they say what the slip says, never what the file "held"
    END: "{file} does not end where its slip says the server left it (the slip says {had} line(s), the file holds "
         "{has}): the file or the slip was changed outside the server",
    # never says where the difference is: the seals may vouch for every line (a file swapped whole, seals and all)
    LAST: "{file} holds {has} line(s), a count its slip allows, but the slip was not written for these lines: the file "
          "or the slip was changed outside the server (the seals fit the file's first {after})",
    # the two below never say "changed": a folder that was moved, or a memory from before seals, looks the same
    UNSEALED: "no seal vouches for these records and no slip could be read for this folder, so none of their {log} "
              "turn(s) and {judgements} judgement(s) could be checked. The first start after an upgrade looks like "
              "this, and so do records whose seals were taken out",
    UNCONFIRMED: "no slip could be read for this folder, so nothing says where its records ended: {log} turn(s) and "
                 "{judgements} judgement(s) come after the latest seal that fits and could not be checked, and lines "
                 "after them may have been removed. A moved or renamed folder looks like this, and so does one whose "
                 "slip was deleted",
    # raised while the memory is empty, so it waits for the first new lines before a seal can carry it (store.Sealer)
    EMPTIED: "both records were found empty, though the slip remembers {log} turn(s) and {judgements} judgement(s): "
             "they were removed or emptied outside the server. A memory folder deleted by hand to start over looks "
             "like this",
}
# the fields a finding of each kind carries beside `kind`: the ones its sentence names (read_back takes no other).
# So a sentence reworded to name other fields changes what is stored, and every finding of that kind already in a
# seal reads back as unreadable. tests/test_integrity.py (KIND_FIELDS) fails on such a change
FIELDS = {kind: {name for _, name, _, _ in Formatter().parse(text) if name} for kind, text in SAYS.items()}
# the slip's format (slip() writes it, read_slip() reads it). 2: its digests are mixed with the slip's own random value
# and the folder's path (salted). 1 held them as a seal prints them and was never released; a slip of it reads as no slip
SLIP = 2
# what reading a value typed by hand can raise (OverflowError: json reads Infinity as a float no int() can take)
TYPED = (KeyError, TypeError, ValueError, AttributeError, OverflowError)
# why the end of the records could not be confirmed at a start, shown as is in the stats. It comes with a finding
# (UNSEALED, UNCONFIRMED)
NOT_CONFIRMED = "the end of the records could not be confirmed at this start: {why}"
NO_SLIP = ("no slip was found for this memory folder (the first start after an upgrade, another computer, a moved or "
           "renamed folder, seals turned back on, or a slip that was deleted)")
BAD_SLIP = "the slip for this memory folder could not be read"
# said in the stats, and after explain()'s words, while this server's latest write of the slip failed (not_written): a
# start with no slip gives a finding whose sentence cannot know that the server itself is why there is none
NOT_WRITTEN = ("The memory server could not write this folder's slip at its latest try ({error}): until it can, expect "
               "each start to say again that the end of the records could not be confirmed. Where the slip can never "
               "be written (a home folder that is read-only, or one rebuilt at every start), {off} turns the seals "
               "off; {details}.")
MOST = 2 ** 63 - 1  # the largest count read back from a seal (read_back): no file holds more lines than that
# what a seal's words must look like before they are shown again: a time, an id
STAMP, ID = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ"), re.compile(r"[0-9a-f]{64}")


def fold(digest: str, line: str) -> str:
    """The running digest after one more line: sha256(the digest so far + the line's text). "" before the first line."""
    return hashlib.sha256(bytes.fromhex(digest) + line.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Sum:
    """How far into a record file: that many non-blank lines, and their running digest."""

    lines: int = 0
    digest: str = ""

    @classmethod
    def read(cls, d) -> "Sum":
        """A {lines, digest} pair as a seal or a slip holds it; one of TYPED for one no server wrote."""
        return cls(int(d["lines"]), str(d["digest"]))

    def add(self, lines: list[str]) -> "Sum":
        digest = self.digest
        for line in lines:
            digest = fold(digest, line)
        return Sum(self.lines + len(lines), digest)

    def trail(self, lines: list[str]) -> list[str]:
        """The running digest after each of `lines` in turn: what a slip's "about to" lists."""
        out, digest = [], self.digest
        for line in lines:
            digest = fold(digest, line)
            out.append(digest)
        return out


def new_salt() -> str:
    """A slip's own random value, made when a slip is written and none could be read. 64 hex characters (ID)."""
    return secrets.token_hex(32)


def salted(salt: str, folder: str, digest: str) -> str:
    """A record's running digest as a slip holds it: sha256(the slip's random value + the folder's path + the digest).
    Every seal prints the plain digest inside the folder, so a slip that held it too could be typed from a seal with
    copy and paste. The path (address.real's spelling, the one the slip's file name is made from) makes a slip speak
    for its own folder only: another memory's records brought in with that memory's slip do not fit.
    This is not a key: whoever can read the slip can work the value out. It only makes that take a computation."""
    return hashlib.sha256(bytes.fromhex(salt) + folder.encode("utf-8") + bytes.fromhex(digest)).hexdigest()


@dataclass(frozen=True)
class Slip:
    """Where the server left each record file: `done` (its lines and digest), and while a write is under way `about`,
    the digest after each line of that write. A file may end at `done`, or `done` plus the first k lines of the write.
    Every digest in it is salted with the slip's own random value (`salt`) and with `folder`: the path of the folder
    it was read for, never the one the slip itself names."""

    salt: str
    folder: str
    done: dict[str, Sum]
    about: dict[str, list[str]]

    def mark(self, s: Sum) -> Sum:
        """A record file as found, as this slip would hold it."""
        return Sum(s.lines, salted(self.salt, self.folder, s.digest))

    def current(self, sums: dict[str, Sum]) -> bool:
        """It says exactly where the files end, with no write under way: nothing to rewrite."""
        return self.done == {name: self.mark(s) for name, s in sums.items()} and not any(self.about.values())


def slip(folder: str, salt: str, done: dict[str, Sum], about: dict[str, list[str]] | None = None) -> dict:
    """The slip's JSON: counts and salted digests, the random value they were salted with, and the folder's path; no
    chat text. done, about: each file's Sum and trail, plain. folder: address.real's spelling of it."""
    return {"v": SLIP, "folder": folder, "salt": salt,
            "done": {name: {"lines": s.lines, "digest": salted(salt, folder, s.digest)} for name, s in done.items()},
            **({"about": {name: [salted(salt, folder, x) for x in trail] for name, trail in about.items()}}
               if about else {})}


def read_slip(text: str, names: tuple[str, ...], folder: str) -> Slip | None:
    """A slip as written by slip(); None for anything else (torn, typed by hand, another format). folder: the path of
    the folder it is read for, as slip() was given it; the slip's own `folder` field is for a person and is not read,
    so a slip copied from another folder cannot name its way in. RecursionError: a slip of nested brackets must read
    as no slip and never stop the open; it is caught here only, not in TYPED, which also words how an import reports
    a line."""
    try:
        d = json.loads(text)
        if d["v"] != SLIP or not _plain(d["salt"], ID):
            return None
        done = {n: Sum.read(d["done"][n]) for n in names}
        about = {n: [str(x) for x in d.get("about", {}).get(n, [])] for n in names}
    except (*TYPED, RecursionError):
        return None
    return Slip(d["salt"], folder, done, about)


def ends(slip: Slip | None, why: str | None, sums: dict[str, Sum], found: list[dict], vouched: dict[str, int],
         names: tuple[str, str]) -> tuple[list[dict], str | None]:
    """(findings, why not confirmed): each record file as found (`sums`), held against where the server left it.
    names: the log's file name, then the judgements' (PARTS' order): each count is taken by name, never by place.

    A file may end as the slip's `done`, or as `done` plus the first k lines of the write it was about to make. Any
    other end is a finding: `end` for a count the server never left, `last` for a count it could have left with lines
    that are not its own. No `last` when the seals already found a change in that file (`found`): an edit further up
    changes the end's digest too.

    No slip (`why`): nothing says where the files ended, and a deleted slip must not be the quiet way round the check.
    One finding about the folder, with how many lines of each file no seal that fits covers (`vouched`): `unconfirmed`,
    or `unsealed` when no seal fits either file.

    Two empty files while the slip remembers lines: `emptied`, with the lines it remembers. Two empty files and no
    slip, or one that remembers none: a new memory, nothing to say."""
    if not any(s.lines for s in sums.values()):
        had = {part: slip.done[name].lines for part, name in zip(PARTS, names)} if slip else {}
        return [{"kind": EMPTIED, **had}] if any(had.values()) else [], None
    if slip is None:
        unchecked = {part: sums[name].lines - vouched[name] for part, name in zip(PARTS, names)}
        kind = UNCONFIRMED if any(vouched.values()) else UNSEALED
        return [{"kind": kind, **unchecked}], NOT_CONFIRMED.format(why=why)
    out = []
    for name in names:
        has, done, about = slip.mark(sums[name]), slip.done[name], slip.about[name]
        k = has.lines - done.lines
        if has == done or (0 < k <= len(about) and about[k - 1] == has.digest):
            continue
        if 0 <= k <= len(about):
            if not any(f["kind"] == CHANGED and f["file"] == name for f in found):
                out.append({"kind": LAST, "file": name, "after": vouched[name], "has": has.lines})
        else:
            out.append({"kind": END, "file": name, "had": done.lines, "has": has.lines})
    return out, None


@dataclass(frozen=True)
class Read:
    """A record file as found: its name, its non-blank lines as text, and the same lines parsed."""

    name: str
    lines: list[str]
    rows: list[dict]


def seal(log: Sum, judgements: Sum, source: str, found: list[dict], created: str, seen: str | None = None) -> dict:
    """The ruling: at this point log.jsonl held `log`, and judgements.jsonl (the lines before this one) `judgements`.
    seen: the user was shown every finding in the seals before this one; it names the latest seal that carried one."""
    d = {"step": SEAL, "source": source, "created": created, **dict(zip(PARTS, (asdict(log), asdict(judgements)))),
         "found": found, **({} if seen is None else {SEEN: seen})}
    return {"id": _seal_id(d), **d}


def _seal_id(d: dict) -> str:
    """A seal's id: a hash of everything else its line says. No line of the file covers the latest seal's own, so one
    edited where it stands (its findings emptied, a mark typed in) must stop being a seal."""
    return _id(SEAL, decision_line({k: v for k, v in d.items() if k != "id"}))


def claims(d: dict) -> tuple[Sum, Sum] | None:
    """What a seal says of (log, judgements); None for a line that only calls itself one: a part no server wrote, or
    an id that is not the hash of what the line says."""
    try:
        if d["id"] != _seal_id(d):
            return None
        log, judgements = (Sum.read(d[part]) for part in PARTS)
    except TYPED:
        return None
    return log, judgements


@dataclass(frozen=True)
class Checked:
    """What check() gives. With no field given: the files were not held against their seals (seals off)."""

    findings: list[dict] = field(default_factory=list)
    sums: dict[str, Sum] = field(default_factory=dict)  # how far each file goes
    sealed: bool = False  # the last judgement is a seal over all of both files: nothing new to seal
    held: set[int] = field(default_factory=set)  # where in judgements.jsonl the seals that fit both files are
    vouched: dict[str, int] = field(default_factory=dict)  # per file, how many lines the latest seal that fits it covers


def check(log: Read, dec: Read) -> Checked:
    """The two files as found, held against the seals in judgements.jsonl.

    The latest seal a file still matches vouches for every line it covers. A seal that no longer matches, with a later
    one that does, was reported before and is not reported again; earlier seals only narrow down where a change sits.
    Lines after the latest matching seal are checked by their numbering: a turn's seq is its place in the file, a
    judgement's source is a turn in the log."""
    said = {i: claims(d) for i, d in enumerate(dec.rows) if d.get("step") == SEAL}
    wanted = {c[0].lines for c in said.values() if c}
    at, run = {0: ""}, ""  # the log's digest at each line count a seal names
    for n, line in enumerate(log.lines, 1):
        run = fold(run, line)
        if n in wanted:
            at[n] = run
    whole = {log.name: Sum(len(log.lines), run)}
    names = (log.name, dec.name)
    good = dict.fromkeys(names, 0)  # how many lines the latest matching seal vouches for
    bad: dict[str, int | None] = dict.fromkeys(names)  # how many the first seal after it covered, if it no longer matches
    run, sealed, held = "", False, set()
    for i, line in enumerate(dec.lines):
        if i in said:
            c = said[i]
            if c is None:  # it calls itself a seal and is not one: it says nothing of the log, and this file was touched
                holds, covered, vouched = {dec.name: False}, {dec.name: i + 1}, {}  # up to this line: it may be the edit
            else:
                holds = {log.name: at.get(c[0].lines) == c[0].digest, dec.name: c[1] == Sum(i, run)}
                covered = {log.name: c[0].lines, dec.name: c[1].lines}
                vouched = {log.name: c[0].lines, dec.name: i + 1}  # the seal's own line stands where it says it does
            for name, ok in holds.items():
                if ok:
                    good[name], bad[name] = vouched[name], None
                elif bad[name] is None:
                    bad[name] = covered[name]
            if c is not None and all(holds.values()):
                held.add(i)
            sealed = i in held and i == len(dec.lines) - 1 and c[0].lines == len(log.lines)
        run = fold(run, line)
    whole[dec.name] = Sum(len(dec.lines), run)
    findings = [{"kind": CHANGED, "file": name, "after": good[name], "upto": bad[name]} for name in names if bad[name] is not None]
    off = [k + 1 for k in range(good[log.name], len(log.rows)) if log.rows[k].get("seq") != k + 1]
    if off:
        findings.append({"kind": SEQ, "file": log.name, "line": off[0], "lines": len(off)})
    turns = {e.get("hash") for e in log.rows}
    lost = [k + 1 for k in range(good[dec.name], len(dec.rows))
            if dec.rows[k].get("source") and dec.rows[k]["source"] not in turns]  # "": a ruling on an empty log
    if lost:
        findings.append({"kind": SOURCE, "file": dec.name, "line": lost[0], "lines": len(lost)})
    return Checked(findings, whole, sealed, held, good)


def keepers(log: Read, events: list, dec: Read) -> tuple[list[dict], list[keep.Kept]]:
    """(findings, refused): every kept sentence of every compact ruling, held against the turn it points at.

    A keeper is pinned on top of every prompt as the user's words, so it must be one compact.extract() gives today for
    a user turn numbered `seq`: that sentence, kind and day. Its words being somewhere in the turn is not enough.
    events: log.jsonl's turns as loaded, one per line of `log`. A turn is found by the seq its own line carries, so a
    line removed elsewhere by hand does not unpin what was kept from later turns.
    refused: the keepers to leave out of the pinned block. One finding per ruling that holds any, naming the line and
    never the sentence; `inside` counts those whose words are at least in the turn (a changed sentence splitter)."""
    said: dict[int, list] = {}  # seq, as the line carries it -> the user turns numbered so (several only after a hand edit)
    for row, e in zip(log.rows, events):
        if e.role == "user" and type(row.get("seq")) is int:
            said.setdefault(row["seq"], []).append(e)
    gives: dict[int, list[tuple]] = {}  # a turn's place -> (kind, sentence, day) of each keeper extract() gives for it

    def holds(k: keep.Kept, e) -> bool:
        if e.seq not in gives:
            gives[e.seq] = [(g.kind, g.text, g.day) for g in keep.extract([e])]
        return (k.kind, k.text, k.day) in gives[e.seq]

    findings, refused = [], []
    for n, d in enumerate(dec.rows, 1):
        if d.get("step") != COMPACT:
            continue
        bad, inside = [], 0
        for k in (keep.Kept(**x) for x in d["kept"]):
            turns = said.get(k.seq, []) if type(k.seq) is int else []
            if not any(holds(k, e) for e in turns):
                bad.append(k)
                if isinstance(k.text, str) and any(_squash(k.text) in _squash(e.text) for e in turns):
                    inside += 1
        if bad:
            refused += bad
            findings.append({"kind": KEEPER, "file": dec.name, "line": n, "sentences": len(bad), "inside": inside})
    return findings, refused


def _squash(text: str) -> str:
    """Every run of spaces and line ends as one space: compact.sentences() joins a lead line to the next one that way."""
    return " ".join(text.split())


def reported(rows: list[dict], held: set[int]) -> list:
    """Every finding in the seals at `held` (those that fit the files): what an earlier open already reported."""
    return [f for i in sorted(held) for f in _found(rows[i])]


def _found(d: dict) -> list:
    return d["found"] if isinstance(d.get("found"), list) else []


def describe(f: dict) -> str:
    return SAYS[f["kind"]].format(**f)


def refusal(news: list[dict]) -> str:
    """Why an archive is not imported: each finding as its sentence, which names files and numbers and none of the
    archive's words."""
    return REFUSED + "; ".join(describe(f) for f in news)


def misshapen(e: Exception) -> str:
    """The refusal of an archive with a line no server wrote (a field missing, or of another type). The error's own
    text is left out: it can quote what the line holds. A fault in the checks raises the same errors, so it points
    at the log."""
    return f"{REFUSED}a line in it does not have the shape of a record ({type(e).__name__}); {DETAILS}"


def unbuilt(e: Exception) -> str:
    """The refusal of an archive whose lines loaded and whose views could not be rebuilt: a value no server wrote, or
    a fault in the code. No error text, as misshapen."""
    return (f"{REFUSED}its lines were read, but the views could not be rebuilt from them ({type(e).__name__}). Either a "
            f"line holds a value no server wrote, or this is a fault in Spookling Memory: {DETAILS}")


def imported(log: Read, dec: Read, sealed: bool, held: set[int], unseen: list[dict], own: list[dict]) -> str | None:
    """What an import's reply adds: how much of the archive no seal covers, whether findings came with it (`unseen`),
    and whether the folder had findings of its own that waited for a seal and got one with the import (`own`: its
    records were found emptied). None when there is none of them. Only for an archive that raised no finding: its
    latest seal, if any, fits both files."""
    parts = []
    if not sealed and (log.lines or dec.lines):
        if held:
            at = max(held)
            parts.append(TAIL.format(log=len(log.lines) - claims(dec.rows[at])[0].lines, judgements=len(dec.lines) - at - 1))
        else:
            parts.append(NO_SEAL)
    if unseen:
        parts.append(WAITING.format(n=len(unseen), command=COMMAND))
    if own:
        parts.append(OWN.format(n=len(own), command=COMMAND))
    return " ".join(parts) or None


def read_back(f, names: tuple[str, ...]) -> dict:
    """A finding from a seal's `found`, with its sentence (`says`). A seal may have been written by hand, so a finding
    is passed on only in the shape the checks give it: a known kind, that kind's fields and no other (FIELDS), one of
    the record files (`names`) if the kind names a file, whole numbers. Anything else becomes UNREADABLE and none of it
    is shown."""
    try:
        if set(f) != FIELDS[f["kind"]] | {"kind"}:
            raise ValueError
        if "file" in f and f["file"] not in names:
            raise ValueError
        out = {k: v if k in ("kind", "file") else _count(v) for k, v in f.items()}
        return {**out, "says": SAYS[f["kind"]].format(**out)}
    except TYPED:
        return {"kind": UNREADABLE, "says": SAYS[UNREADABLE]}


def _count(v) -> int:
    """A count as the checks write it: a whole number from zero to MOST. ValueError for anything int() would only
    make one of (a fraction, true, digits in a string) and for a number no file's line count can be."""
    if type(v) is not int or not 0 <= v <= MOST:
        raise ValueError
    return v


def unseen(rows: list[dict], held: set[int], names: tuple[str, ...]) -> list[dict]:
    """The findings the user has not marked as seen, oldest first: those in the seals after the latest one that carries
    the user's mark (SEEN). held: the places of the seals to believe (check's, plus the ones this server wrote); a mark
    counts only on one of them, so a line added by hand that says "seen" clears nothing. names: as read_back."""
    out: list[dict] = []
    for i, d in enumerate(rows):
        if d.get("step") != SEAL:
            continue
        if SEEN in d and i in held:
            out = []
        out += findings_in(d, names)
    return out


def findings_in(d: dict, names: tuple[str, ...]) -> list[dict]:
    """The findings one seal carries, as unseen() gives them: with their sentence and the seal's id and time."""
    where = {"seal": _plain(d.get("id"), ID), "at": _plain(d.get("created"), STAMP)}
    return [read_back(f, names) | where for f in _found(d)]


def _plain(value, shape: re.Pattern) -> str:
    return value if isinstance(value, str) and shape.fullmatch(value) else ""


def waiting(owed: list[dict]) -> list[dict]:
    """The findings no seal carries yet, each with its sentence (`says`): what the stats show beside `unseen`. They
    name no seal, so they cannot be marked as seen; the server made them itself, so nothing is read back."""
    return [{**f, "says": describe(f)} for f in owed]


def notice(unseen: list[dict]) -> str | None:
    """One line for the user while findings wait to be seen; every prompt hook shows it. None when none wait. When
    all that waits is an end that could not be confirmed (UNSEALED, UNCONFIRMED), it does not say "changed".
    Otherwise it names the files the findings are about and says that something was changed, never that those files
    were: a check holds a file against a seal or a slip, and cannot tell which of the two was changed (END, LAST).
    unseen: those in the seals and those that wait for one; only `kind` and `file` are read."""
    if not unseen:
        return None
    look = f"Run {COMMAND} in a terminal to see what was found; this line stays until you mark it as seen."
    if _no_change(unseen):
        return f"Spookling Memory could not confirm that its records are as the memory server left them. {look}"
    files = sorted({f["file"] for f in unseen if "file" in f})
    what = " and ".join(files) or "the memory's records"
    return (f"Spookling Memory: {what} did not pass the memory server's checks: something was changed outside the "
            f"memory server, so the memory may hold text you did not write or miss text you did. {look}")


def _no_change(found: list[dict]) -> bool:
    """All of them are an end that could not be confirmed: nothing among them says a record was changed."""
    return all(f["kind"] in (UNSEALED, UNCONFIRMED) for f in found)


def not_written(error: str | None) -> str | None:
    """What the stats say while this server's latest write of the slip failed (error: the exception's type; its own
    text may hold a path and stays in server.log). None while the slip is written."""
    return NOT_WRITTEN.format(error=error, off=NO_SEALS, details=DETAILS) if error else None


def explain(unseen: list[dict], waiting: list[dict], names: tuple[str, str], slip: str | None = None) -> str | None:
    """What the findings that wait mean, in words for the user: `spookling check` prints it under the list of them
    and has no wording of its own for it (cli/src/local.js). None when none wait. Worded here, beside notice() and by
    the same rule (_no_change), so the command a line sends the user to cannot say more than the line does.
    waiting: the findings no seal carries yet. names: the log's file name, then the judgements'. slip: not_written()'s
    words, which end it: a finding about a missing slip cannot say that this server is why it is missing."""
    found = unseen + waiting
    if not found:
        return None
    says = f"{names[0]} and {names[1]} are the memory's two records. "
    if _no_change(found):
        says += ("The memory server could not confirm that they are as it left them, which is not proof that anything "
                 "was changed: each line above says what else looks like this. The memory works as before. If that is "
                 "what happened there is nothing to do; if not, lines may have been added or removed outside the "
                 f"memory server, and {DETAILS}.")
    else:
        says += ("Something other than the memory server changed them, or the slip it keeps for them: an editor, a "
                 "script, a sync tool or another program. The memory still works, but it may now hold text you did "
                 "not write, or miss text you did. "
                 f"If the change was yours there is nothing to do; if not, {DETAILS}.")
    if waiting:
        says += (f" {len(waiting)} of the finding(s) above are not in the records yet: the memory server could not "
                 "write there, or the memory is empty and gets them with its first new turn. Until they are written "
                 "they cannot be marked as seen, and the line under your prompts stays.")
    return f"{says} {slip}" if slip else says
