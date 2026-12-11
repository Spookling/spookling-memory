"""The slip: where each record file ended, kept outside the memory folder (~/.spookling/slips/<folder id>.json).

Nothing inside a file can vouch for its own last line: a line added after the latest seal looks normal, and lines cut
off the end leave a shorter file that looks complete. The server writes the slip around every write ("about to", the
two files, "done"), and at the next start each file must end as "done" or as "done" plus that batch. Any other end is
a finding (`end` when the count differs, `last` when it is the same). With no slip to read, nothing says where the
files ended: that is a finding too (`unconfirmed`, or `unsealed` when no seal fits either), said once and never as a
change. Every test runs in a home of its own (conftest.own_home)."""
import json
import logging
import re
import shutil
from pathlib import Path

import pytest
from conftest import AFTER, HISTORY, NOW, fill, turns
from fastapi.testclient import TestClient
from test_integrity import (PLANT, RULE, before_seals, exported, findings, kept_line, lines, no_room_for_a_seal, pinned, seals,
                            slip, stopped, turn, unseen, waiting_for_a_seal)
from test_integrity import put as put_lines

from spookling_memory import address, hooks
from spookling_memory import store as store_mod
from spookling_memory.api import create_app
from spookling_memory.integrity import (CHANGED, COMMAND, DETAILS, EMPTIED, END, LAST, NO_SEALS, SEAL, UNCONFIRMED, UNSEALED,
                                        Sum)
from spookling_memory.portability import read_archive
from spookling_memory.store import JUDGEMENTS, LOG, unlock

LATER = "2025-02-10T09:00:00Z"


class Kill(BaseException):
    """The process stops here: no exception handler of the server's own runs."""


def kinds(store) -> list[tuple[str, str | None]]:
    """Each finding of this start as (kind, file); a finding about the folder names no file."""
    return [(f["kind"], f.get("file")) for f in findings(store)]


def end(store):
    """Why the end of the records could not be confirmed at this start; None when it was."""
    return store.stats()["integrity"]["unconfirmed"]


def abandon(s) -> None:
    """A kill: the process is gone, so there is no clean stop and no closing seal, and the OS frees the lock. The
    fixture's close() then does nothing."""
    s.mem.close()
    unlock(s._lockfile)
    s.failed = RuntimeError("killed")


def on_slip(monkeypatch, fail: BaseException, at: int = 1) -> None:
    """Counting from now, the `at`-th write of a slip and every one after it raises `fail`; other files are written as
    usual. Removing a slip is not a write: it still works."""
    real, n = address.put, [0]

    def put(dest, info, *a, **k):
        if Path(dest).parent.name == "slips":
            n[0] += 1
            if n[0] >= at:
                raise fail
        return real(dest, info, *a, **k)

    monkeypatch.setattr(address, "put", put)


def on_append(monkeypatch, name: str) -> None:
    """The next append of lines to `name` (log.jsonl or judgements.jsonl) is where the process stops."""
    real = store_mod.append

    def append(path, new, left):
        if new and Path(path).name == name:
            raise Kill
        return real(path, new, left)

    monkeypatch.setattr(store_mod, "append", append)


def forged_turn(folder) -> None:
    """A turn added at the end of log.jsonl by hand, its hash and number correct: the recipe is public."""
    path = folder / LOG
    have = lines(path)
    put_lines(path, have + [turn(len(have) + 1, "user", PLANT, "s9")])


def killed_run(open_store, tmp_path):
    """A first run that ends in a kill: written and never sealed (no clean stop, under an hour). Its folder."""
    s = open_store()
    fill(s)
    abandon(s)
    return tmp_path / "m"


# --- the slip itself ---------------------------------------------------------------------------------------------

def test_a_clean_stop_leaves_a_slip_the_next_start_confirms(open_store, tmp_path):
    stopped(open_store)
    assert slip(tmp_path / "m").exists()
    s = open_store()
    assert kinds(s) == [] and end(s) is None


def test_the_slip_holds_counts_and_digests_and_no_chat_text(open_store, tmp_path):
    stopped(open_store)
    text = slip(tmp_path / "m").read_text(encoding="utf-8")
    json.loads(text)
    for word in ("Toyota", "Pixel", "Postgres", "jazz", "Noted"):
        assert word not in text


def test_an_empty_memory_gets_a_slip_at_its_first_start(open_store, tmp_path):
    s = open_store()
    assert slip(tmp_path / "m").exists() and end(s) is None


def told(folder) -> dict:
    """The slip of a memory folder, as JSON."""
    return json.loads(slip(folder).read_text(encoding="utf-8"))


def test_the_slip_has_a_random_value_of_its_own_and_holds_no_digest_a_seal_prints(open_store, tmp_path):
    """I171: every seal prints each record's lines and digest inside the folder. Were the slip to hold the same pair,
    a slip could be typed from a seal with copy and paste. So the slip's digests are mixed with a random value made
    for this slip and kept in it; it stays the same from one start to the next, and each folder has its own."""
    stopped(open_store)
    folder = tmp_path / "m"
    first = told(folder)
    assert re.fullmatch("[0-9a-f]{64}", first["salt"])
    printed = {d[part]["digest"] for d in seals(folder) for part in ("log", "judgements")}
    plain = {f: Sum().add(lines(folder / f)).digest for f in (LOG, JUDGEMENTS)}  # each record's digest as it is now
    for f in (LOG, JUDGEMENTS):
        assert first["done"][f]["lines"] == len(lines(folder / f))
        assert first["done"][f]["digest"] not in printed | {plain[f]}
    s = open_store()
    s.ingest("s5", turns(["We decided to ship the importer on Friday."]), LATER)
    s.close()
    assert told(folder)["salt"] == first["salt"] and told(folder)["done"] != first["done"]
    stopped(lambda: open_store("b"))
    assert told(tmp_path / "b")["salt"] != first["salt"]


@pytest.mark.parametrize("how", ["pasted into the real slip", "a slip typed whole, with no value of its own"])
def test_a_slip_made_from_a_seals_own_numbers_does_not_pass(open_store, tmp_path, how):
    """I171: a rule given after a clean stop, then the records cut back to that stop's seal and the slip made to say
    so from the numbers that seal prints. No digest is worked out for it, and it must not be a quiet way to take
    lines away."""
    stopped(open_store)
    folder = tmp_path / "m"
    s = open_store()
    s.ingest("s5", turns([RULE]), LATER)
    s.compact("s5")
    s.close()
    assert RULE in pinned_after_restart(open_store)
    dec = lines(folder / JUDGEMENTS)
    at = [i for i, x in enumerate(dec) if json.loads(x)["step"] == SEAL][0]  # the first run's closing seal
    seal = json.loads(dec[at])
    put_lines(folder / JUDGEMENTS, dec[:at])
    put_lines(folder / LOG, lines(folder / LOG)[:seal["log"]["lines"]])
    said = told(folder) if how.startswith("pasted") else {"v": 1, "folder": address.real(folder)}
    said.pop("about", None)
    said["done"] = {LOG: seal["log"], JUDGEMENTS: seal["judgements"]}
    slip(folder).write_text(json.dumps(said), encoding="utf-8")
    t = open_store()
    # typed whole it reads as no slip; and the cut took the only seal, so nothing vouches for what is left
    assert kinds(t) == ([(LAST, LOG), (LAST, JUDGEMENTS)] if how.startswith("pasted") else [(UNSEALED, None)])
    assert t.notice()


def pinned_after_restart(open_store) -> str:
    s = open_store()
    out = pinned(s)
    s.close()
    return out


# --- a stop at each step of a write (about to, log.jsonl, judgements.jsonl, done) ---------------------------------

def test_stopped_before_the_log_is_written_the_files_still_end_as_done(open_store, tmp_path, monkeypatch):
    stopped(open_store)
    s = open_store()
    on_append(monkeypatch, LOG)
    with pytest.raises(Kill):
        s.ingest("s5", turns(["We decided to ship the importer on Friday."]), LATER)
    abandon(s)
    monkeypatch.undo()
    t = open_store()
    assert kinds(t) == [] and end(t) is None


def test_stopped_between_the_log_and_the_judgements_is_an_interrupted_write(open_store, tmp_path, monkeypatch):
    archive, _ = exported(open_store, tmp_path)
    s = open_store("x")
    assert slip(tmp_path / "x").exists()  # the empty memory's slip: nothing written yet
    on_append(monkeypatch, JUDGEMENTS)
    with pytest.raises(Kill):
        s.restore(*read_archive(archive)[:2])  # an import writes both files in one batch
    abandon(s)
    monkeypatch.undo()
    t = open_store("x")
    assert not {k for k, _ in kinds(t)} & {END, LAST} and end(t) is None


def test_stopped_before_done_the_slip_is_brought_up_to_date(open_store, tmp_path, monkeypatch):
    stopped(open_store)
    s = open_store()
    on_slip(monkeypatch, Kill(), at=2)  # 1: "about to", 2: "done"
    with pytest.raises(Kill):
        s.ingest("s5", turns(["We decided to ship the importer on Friday."]), LATER)
    abandon(s)
    monkeypatch.undo()
    folder = tmp_path / "m"
    t = open_store()
    assert kinds(t) == [] and end(t) is None
    done = json.loads(slip(folder).read_text(encoding="utf-8"))["done"]
    assert done[LOG]["lines"] == len(lines(folder / LOG))


def test_part_of_a_batch_on_disk_is_an_interrupted_write(open_store, tmp_path, monkeypatch):
    stopped(open_store)
    s = open_store()
    on_slip(monkeypatch, Kill(), at=2)
    with pytest.raises(Kill):
        s.ingest("s5", turns(["We decided to ship the importer on Friday."]), LATER)  # two lines: the turn and "Noted."
    abandon(s)
    monkeypatch.undo()
    path = tmp_path / "m" / LOG
    put_lines(path, lines(path)[:-1])  # only the first of the two reached the disk
    t = open_store()
    assert kinds(t) == [] and end(t) is None


# --- an end that is not where the server left it ------------------------------------------------------------------

def test_lines_cut_off_an_unsealed_end_are_reported(open_store, tmp_path):
    path = killed_run(open_store, tmp_path) / JUDGEMENTS
    put_lines(path, lines(path)[:-1])
    s = open_store()
    assert kinds(s) == [(END, JUDGEMENTS)]


def test_a_changed_last_line_in_an_unsealed_tail_is_last_only(open_store, tmp_path):
    path = killed_run(open_store, tmp_path) / JUDGEMENTS
    put_lines(path, [x.replace("Toyota Corolla", "Tesla Model 3") for x in lines(path)])
    n = len(lines(path))
    s = open_store()
    assert kinds(s) == [(LAST, JUDGEMENTS)]
    says = unseen(s)[0]["says"]
    assert f"{JUDGEMENTS} holds {n} line(s)" in says and "the slip was not written for these lines" in says
    assert "first 0" in says


def test_a_folder_swapped_for_one_with_the_same_counts_is_last_and_said_truly(open_store, tmp_path):
    """The seals in the swapped files fit every line of them, so the sentence must not place the change after some
    line: there is no such line. It says what is known: the count is one the server could have left, the lines are
    not the ones the slip was written for, and how far the file's own seals reach."""
    stopped(open_store)
    b = open_store("b")
    fill(b, [(f"t{sid}", ts, users) for sid, ts, users in HISTORY])  # the same chats under other ids: same counts
    b.retrieve("What car do I drive?", NOW)
    b.close()
    for f in (LOG, JUDGEMENTS):
        assert len(lines(tmp_path / "b" / f)) == len(lines(tmp_path / "m" / f))
        shutil.copy(tmp_path / "b" / f, tmp_path / "m" / f)
    s = open_store()
    assert kinds(s) == [(LAST, LOG), (LAST, JUDGEMENTS)]
    for f in unseen(s):
        n = len(lines(tmp_path / "b" / f["file"]))
        assert f["after"] == f["has"] == n  # the file's own seals vouch for all of it
        assert f"holds {n} line(s)" in f["says"] and f"the seals fit the file's first {n})" in f["says"]
        assert "last line" not in f["says"] and "in the file" not in f["says"]  # log.jsonl's seals are in judgements.jsonl


def test_a_changed_sealed_line_is_changed_only_not_last(open_store, tmp_path):
    """The digest is a chain: an edit before the end changes the end's digest too. `last` would then say the last lines
    were changed, which is false; the seal's finding already says where."""
    stopped(open_store)
    path = tmp_path / "m" / JUDGEMENTS
    put_lines(path, [x.replace("Toyota Corolla", "Tesla Model 3") for x in lines(path)])
    s = open_store()
    assert kinds(s) == [(CHANGED, JUDGEMENTS)]


def test_a_folder_replaced_by_another_memorys_files_is_reported(open_store, tmp_path):
    """Its own seals fit it: only the slip, outside the folder, knows these are not the lines this folder ended with."""
    stopped(open_store)
    b = open_store("b")
    fill(b, [AFTER])
    b.retrieve("What car do I drive?", NOW)
    b.close()
    for f in (LOG, JUDGEMENTS):
        shutil.copy(tmp_path / "b" / f, tmp_path / "m" / f)
    s = open_store()
    assert (END, LOG) in kinds(s)
    assert not [k for k, _ in kinds(s) if k == CHANGED]


@pytest.mark.parametrize("retyped", [False, True], ids=["the slip as copied", "its folder field retyped"])
def test_another_memorys_records_brought_in_with_that_memorys_own_slip_are_reported(open_store, tmp_path, retyped):
    """The other memory's records and seals fit each other, and its slip fits them: copied over together they must
    not pass. A slip speaks for one folder only: its digests are mixed with that folder's path, as the server spells
    it, and never with the path the slip itself names. So a slip copied from another folder vouches for nothing here,
    and the start says `last`: counts this folder's slip names, lines this folder's server did not write."""
    stopped(open_store)
    b = open_store("b")
    fill(b, [AFTER])
    b.retrieve("What car do I drive?", NOW)
    b.close()
    for f in (LOG, JUDGEMENTS):
        shutil.copy(tmp_path / "b" / f, tmp_path / "m" / f)
    shutil.copy(slip(tmp_path / "b"), slip(tmp_path / "m"))
    if retyped:
        slip(tmp_path / "m").write_text(json.dumps(told(tmp_path / "m") | {"folder": address.real(tmp_path / "m")}),
                                        encoding="utf-8")
    s = open_store()
    assert kinds(s) == [(LAST, LOG), (LAST, JUDGEMENTS)]
    assert "changed outside the memory server" in s.notice()


@pytest.mark.parametrize("same_counts", [False, True], ids=["other counts: end", "the same counts: last"])
def test_a_slip_from_another_folder_over_untouched_records_is_not_said_as_a_changed_record(open_store, tmp_path, same_counts):
    """I179: only the slip was swapped; the records are as the server left them. A start cannot tell which of the two
    was changed. So no sentence may say that the file held lines it never held, that its lines are not the server's
    own, or that the record was changed: each says that the file and its slip disagree and that one of them was
    changed outside the server."""
    stopped(open_store)
    b = open_store("b")
    fill(b, [(f"t{sid}", ts, users) for sid, ts, users in HISTORY] if same_counts else [AFTER])
    b.retrieve("What car do I drive?", NOW)
    b.close()
    shutil.copy(slip(tmp_path / "b"), slip(tmp_path / "m"))
    s = open_store()
    assert kinds(s) == [(LAST if same_counts else END, LOG), (LAST if same_counts else END, JUDGEMENTS)]
    for f in unseen(s):
        assert "the file or the slip was changed outside the server" in f["says"]
        assert "it held" not in f["says"] and "not the lines it wrote" not in f["says"]
        if not same_counts:
            assert f"the slip says {len(lines(tmp_path / 'b' / f['file']))} line(s)" in f["says"]
    line = s.notice()
    assert "were changed" not in line and LOG in line and JUDGEMENTS in line
    assert "did not pass the memory server's checks: something was changed outside the memory server" in line
    assert "changed them, or the slip" in s.stats()["integrity"]["explain"]


def test_a_folders_own_slip_still_confirms_it_however_the_folder_is_spelled(open_store, tmp_path):
    """The path mixed into the slip is address.real's, the one the slip's own file name is made from: the same folder
    reached through another spelling finds the same slip and is confirmed by it."""
    stopped(open_store)
    (tmp_path / "x").mkdir()
    s = open_store("x/../m")
    assert kinds(s) == [] and end(s) is None


# --- an end that cannot be confirmed: a finding, said once, and never called a change -----------------------------

def sealed_nothing_after() -> dict:
    """The finding of a start with no slip whose files end at a seal that fits: no line is unchecked."""
    return {"kind": UNCONFIRMED, "log": 0, "judgements": 0}


@pytest.mark.parametrize("how", ["missing", "unreadable", "a count that is no number"])
def test_no_slip_is_a_finding_at_that_start_and_waits_to_be_seen(open_store, tmp_path, how):
    """Without the slip nothing says where the files ended, and deleting it is the cheapest way round the whole check.
    So it is said like any finding, once, until the user has looked; the reason stays in the stats for that start."""
    stopped(open_store)
    path = slip(tmp_path / "m")
    if how == "missing":
        path.unlink()
    elif how == "unreadable":
        path.write_text("{", encoding="utf-8")
    else:  # "Infinity": json reads it as a float no int() can take
        d = json.loads(path.read_text(encoding="utf-8"))
        d["done"][LOG]["lines"] = float("inf")
        path.write_text(json.dumps(d), encoding="utf-8")
    s = open_store()
    assert findings(s) == [sealed_nothing_after()] and end(s)
    assert [f["kind"] for f in unseen(s)] == [UNCONFIRMED] and "may have been removed" in unseen(s)[0]["says"]
    assert seals(tmp_path / "m")[-1]["found"] == [sealed_nothing_after()]  # in a record before the slip is written again
    s.close()
    t = open_store()
    assert findings(t) == [] and end(t) is None  # a new slip started: not news at every start
    assert [f["kind"] for f in unseen(t)] == [UNCONFIRMED] and t.notice()  # and it still waits for the user
    t.seen(unseen(t)[-1]["seal"])
    assert unseen(t) == [] and t.notice() is None


@pytest.mark.parametrize("text", ["[" * 100_000, '{"v":2,"done":' + "[" * 100_000], ids=["brackets", "brackets inside"])
def test_a_slip_json_cannot_read_without_recursing_never_stops_the_open(open_store, tmp_path, text):
    """I174: one file outside the memory folder must not lock the user out. A slip of nested brackets is an unreadable
    slip like any other: the memory opens and says the end could not be confirmed."""
    stopped(open_store)
    slip(tmp_path / "m").write_text(text, encoding="utf-8")
    s = open_store()
    assert findings(s) == [sealed_nothing_after()] and "could not be read" in end(s)


def test_the_line_for_an_end_that_cannot_be_confirmed_does_not_say_changed(open_store, tmp_path):
    """A moved folder has no slip either: the line under prompts says what is known, not that something was changed.
    With a change waiting as well, the line is the one a change gets."""
    stopped(open_store)
    folder = tmp_path / "m"
    slip(folder).unlink()
    s = open_store()
    c = TestClient(create_app(s), base_url="http://127.0.0.1:7447")
    r = c.post("/v1/hook/user-prompt-submit", json={"session_id": "s", "prompt": "What is the weather like?"})
    alert = json.loads(r.headers[hooks.PULSE])["alert"]
    assert alert == s.notice() and COMMAND in alert and "could not confirm" in alert
    assert "changed" not in alert and "did not write" not in alert
    assert COMMAND not in r.text  # for the user: the model reads no more
    s.close()
    forged_turn(folder)
    t = open_store()
    assert {f["kind"] for f in unseen(t)} == {UNCONFIRMED, END}
    assert "changed outside the memory server" in t.notice() and LOG in t.notice()


def test_the_stats_explain_what_waits_in_the_servers_words_and_never_call_an_unconfirmed_end_a_change(open_store, tmp_path,
                                                                                                    monkeypatch):
    """I173: `spookling check` prints this paragraph under the findings. It is worded here, beside the line under
    prompts, so the two cannot drift apart: an upgrade or a moved folder is not "something changed your records"."""
    stopped(open_store)
    folder = tmp_path / "m"
    explain = lambda store: store.stats()["integrity"]["explain"]  # noqa: E731
    s = open_store()
    assert explain(s) is None  # nothing waits
    s.close()
    slip(folder).unlink()
    s = open_store()
    assert "could not confirm" in explain(s) and LOG in explain(s) and JUDGEMENTS in explain(s)
    assert "changed them" not in explain(s) and "did not write" not in explain(s) and "cannot be marked" not in explain(s)
    s.close()
    forged_turn(folder)
    no_room_for_a_seal(monkeypatch)
    t = open_store()  # an `end`, and no seal can be written for it
    assert "changed them" in explain(t) and "did not write" in explain(t)
    assert "not in the records yet" in explain(t) and "cannot be marked as seen" in explain(t)
    monkeypatch.undo()
    assert "changed them" in explain(t) and "cannot be marked" not in explain(t)  # the seal was written before this look


def test_lines_added_after_the_last_seal_with_the_slip_deleted_are_said(open_store, tmp_path):
    """I169: a turn and a ruling that keeps a rule from it, added at the end, and the slip deleted. No digest has to be
    worked out for it. The check reports and does not guess, so the rule is pinned all the same; what it must not be
    is silent."""
    stopped(open_store)
    folder = tmp_path / "m"
    forged_turn(folder)
    said = json.loads(lines(folder / LOG)[-1])
    put_lines(folder / JUDGEMENTS, lines(folder / JUDGEMENTS) + [kept_line(said["hash"], "s9", PLANT, said["seq"])])
    slip(folder).unlink()
    s = open_store()
    assert findings(s) == [{"kind": UNCONFIRMED, "log": 1, "judgements": 1}]
    assert "1 turn(s) and 1 judgement(s)" in unseen(s)[0]["says"] and s.notice()
    assert PLANT in pinned(s)


def test_every_seal_cut_out_with_the_slip_deleted_is_said(open_store, tmp_path):
    """I169, the second way: with no seal and no slip the records look like those of a version before seals, and a
    judgement changed in them is held against nothing. The start says that nothing could be checked."""
    stopped(open_store)
    folder = tmp_path / "m"
    before_seals(folder / JUDGEMENTS)
    put_lines(folder / JUDGEMENTS, [x.replace("Toyota Corolla", "Tesla Model 3") for x in lines(folder / JUDGEMENTS)])
    n = {f: len(lines(folder / f)) for f in (LOG, JUDGEMENTS)}
    s = open_store()
    assert findings(s) == [{"kind": UNSEALED, "log": n[LOG], "judgements": n[JUDGEMENTS]}]
    says = unseen(s)[0]["says"]
    assert f"{n[LOG]} turn(s) and {n[JUDGEMENTS]} judgement(s)" in says and "seals were taken out" in says
    assert "could not confirm" in s.notice()


def test_a_folder_under_another_path_is_said_once(open_store, tmp_path):
    """The slip is named after the folder's path, so a folder moved, renamed or copied has none: one line, once."""
    stopped(open_store)
    moved = tmp_path / "moved"
    moved.mkdir()
    for f in (LOG, JUDGEMENTS):
        shutil.copy(tmp_path / "m" / f, moved / f)
    s = open_store("moved")
    assert findings(s) == [sealed_nothing_after()]
    s.close()
    assert findings(open_store("moved")) == []


def emptied(folder) -> dict:
    """Both records of a stopped memory removed by hand; the finding the next start must raise (the slip remembers)."""
    wiped = {"kind": EMPTIED, "log": len(lines(folder / LOG)), "judgements": len(lines(folder / JUDGEMENTS))}
    for f in (LOG, JUDGEMENTS):
        (folder / f).unlink()
    return wiped


def test_a_memory_emptied_outside_the_server_is_said_and_sealed_with_the_first_new_lines(open_store, tmp_path):
    """I177: a wipe is the most destructive change there is. An empty memory has no seal to carry the finding, and one
    written into it would stop an import. So the finding waits in memory, the slip is left alone (every start finds
    it again), the user is told under each prompt, and the first new lines bring a seal that holds it."""
    stopped(open_store)
    folder = tmp_path / "m"
    was = slip(folder).read_text(encoding="utf-8")
    wiped = emptied(folder)
    s = open_store()
    assert findings(s) == [wiped] and end(s) is None  # held against the slip and found different: a finding, like `end`
    assert [f["kind"] for f in waiting_for_a_seal(s)] == [EMPTIED] and unseen(s) == []
    assert f"{wiped['log']} turn(s) and {wiped['judgements']} judgement(s)" in waiting_for_a_seal(s)[0]["says"]
    assert "changed outside the memory server" in s.notice() and "miss text you did" in s.notice()
    with pytest.raises(ValueError, match="not in the records yet"):  # no seal to name, so nothing to mark: said so
        s.seen("0" * 64)
    s.close()
    assert not (folder / JUDGEMENTS).exists() or lines(folder / JUDGEMENTS) == []  # the folder stays empty
    assert slip(folder).read_text(encoding="utf-8") == was  # and the slip as it was
    t = open_store()
    assert findings(t) == [wiped]  # so it is found again
    t.ingest("s5", turns(["We decided to ship the importer on Friday."]), LATER)
    (seal,) = seals(folder)  # written with the first new lines, not at some later call
    assert seal["found"] == [wiped]
    assert [f["kind"] for f in unseen(t)] == [EMPTIED] and waiting_for_a_seal(t) == [] and t.notice()
    t.close()
    u = open_store()
    assert findings(u) == [] and [f["kind"] for f in unseen(u)] == [EMPTIED] and u.notice()  # said once, and it waits
    u.seen(unseen(u)[-1]["seal"])
    assert u.notice() is None


def test_an_emptied_memory_whose_slip_is_gone_too_looks_like_a_new_install(open_store, tmp_path):
    """The limit, said in the README: with both records and the slip gone nothing is left to hold anything against."""
    stopped(open_store)
    folder = tmp_path / "m"
    emptied(folder)
    slip(folder).unlink()
    s = open_store()
    assert findings(s) == [] and end(s) is None and s.notice() is None


# --- hole 1: a finding of the slip is recorded before the slip is rewritten ---------------------------------------

def test_an_end_finding_is_reported_once_across_clean_restarts(open_store, tmp_path):
    """A turn added after the last seal is the case seals alone cannot see: the latest seal still fits the lines it
    covers. The slip shows it, at that start and not at each one after."""
    stopped(open_store)
    forged_turn(tmp_path / "m")
    s = open_store()
    assert kinds(s) == [(END, LOG)]
    assert [f["kind"] for f in unseen(s)] == [END]
    s.close()
    t = open_store()
    assert kinds(t) == [] and [f["kind"] for f in unseen(t)] == [END]
    t.close()
    assert kinds(open_store()) == []


def test_a_stop_before_the_findings_seal_reports_it_again(open_store, tmp_path, monkeypatch):
    stopped(open_store)
    forged_turn(tmp_path / "m")
    on_append(monkeypatch, JUDGEMENTS)  # the open's first write is the seal that carries the finding
    with pytest.raises(Kill):
        open_store()
    monkeypatch.undo()
    s = open_store()
    assert (END, LOG) in kinds(s)


def test_a_stop_between_the_seal_and_the_slips_rewrite_repeats_once_then_not_again(open_store, tmp_path, monkeypatch):
    """The documented limit: the seal is on disk, the slip is not yet rewritten. The next start reports the end again,
    and an end of judgements.jsonl too (it holds the seal the slip never heard of); after that, nothing."""
    stopped(open_store)
    folder = tmp_path / "m"
    had = {f: len(lines(folder / f)) for f in (LOG, JUDGEMENTS)}  # what the slip remembers
    forged_turn(folder)
    on_slip(monkeypatch, Kill())
    with pytest.raises(Kill):
        open_store()
    monkeypatch.undo()
    dec = lines(folder / JUDGEMENTS)
    assert len(dec) == had[JUDGEMENTS] + 1  # one line more, and that line is the seal that carries the finding
    last = json.loads(dec[-1])
    assert last["step"] == SEAL and [f["kind"] for f in last["found"]] == [END]  # the finding reached a record first
    s = open_store()
    assert sorted(findings(s), key=lambda f: f["file"]) == [
        {"kind": END, "file": JUDGEMENTS, "had": had[JUDGEMENTS], "has": had[JUDGEMENTS] + 1},  # the seal
        {"kind": END, "file": LOG, "had": had[LOG], "has": had[LOG] + 1}]  # the forged turn, again
    s.close()
    assert kinds(open_store()) == []


# --- hole 2: a slip that cannot be written never stops a turn -----------------------------------------------------

def test_a_slip_that_cannot_be_written_never_stops_a_turn_and_is_logged_once(open_store, tmp_path, monkeypatch, caplog):
    stopped(open_store)
    folder = tmp_path / "m"
    s = open_store()
    before = len(lines(folder / LOG))
    on_slip(monkeypatch, RuntimeError("a bug in the slip"))
    with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        assert s.ingest("s5", turns(["We decided to ship the importer on Friday."]), LATER) == 2
        assert s.ingest("s6", turns(["The demo moved to Thursday."]), "2025-02-11T09:00:00Z") == 2
    assert len(lines(folder / LOG)) == before + 4
    assert len([r for r in caplog.records if "slip" in r.getMessage()]) == 1
    monkeypatch.undo()
    s.ingest("s7", turns(["I bought a new desk lamp."]), "2025-02-12T09:00:00Z")  # the slip is put right
    s.close()
    t = open_store()
    assert kinds(t) == [] and end(t) is None


def test_a_slip_that_cannot_be_rewritten_is_removed_so_a_kill_is_not_a_false_end(open_store, tmp_path, monkeypatch):
    """A slip that cannot be written is removed. The slip on disk still says where the files ended before this write; left
    there, a kill before it is put right reads as lines added outside the server. Removed, it reads as not confirmed:
    a finding that says so, and not one that says the end was changed."""
    stopped(open_store)
    s = open_store()
    on_slip(monkeypatch, OSError("the disk is full"))
    s.ingest("s5", turns(["We decided to ship the importer on Friday."]), LATER)
    assert not slip(tmp_path / "m").exists()
    abandon(s)
    monkeypatch.undo()
    t = open_store()
    assert kinds(t) == [(UNCONFIRMED, None)] and end(t)  # said as not confirmed, never as an `end`
    assert findings(t)[0]["log"] == 2  # the turn and "Noted.", written after the latest seal


def test_a_slip_that_cannot_be_written_is_said_where_the_user_looks_and_not_in_the_log_alone(open_store, tmp_path,
                                                                                            monkeypatch):
    """I175: where the slip can never be written (a read-only home, one rebuilt at every start), each start says
    `unconfirmed` again, also after the last one was marked as seen, and that finding's sentence offers only a moved
    folder or a deleted slip. So the stats say that this server could not write its slip, with the way out, and the
    explanation `spookling check` prints ends with the same words. It stops being said once the slip is written."""
    stopped(open_store)
    said = lambda store: store.stats()["integrity"]  # noqa: E731
    s = open_store()
    on_slip(monkeypatch, OSError("read-only home"))
    assert said(s)["slip_error"] is None  # no slip was written yet: nothing failed
    s.ingest("s5", turns(["We decided to ship the importer on Friday."]), LATER)
    for word in ("could not write", "slip", "OSError", NO_SEALS, DETAILS):
        assert word in said(s)["slip_error"]
    assert "read-only home" not in said(s)["slip_error"]  # an error's own text may hold a path: server.log has it
    s.close()
    for _ in range(2):
        t = open_store()
        assert kinds(t) == [(UNCONFIRMED, None)]
        assert said(t)["explain"].endswith(said(t)["slip_error"])
        t.seen(unseen(t)[-1]["seal"])
        assert said(t)["explain"] is None and said(t)["slip_error"]  # nothing waits, and the cause is still said
        t.close()
    monkeypatch.undo()
    t = open_store()  # the last start no slip could be written for; this one writes it
    assert kinds(t) == [(UNCONFIRMED, None)] and said(t)["slip_error"] is None
    assert "slip" not in said(t)["explain"].split("nothing to do")[1]
    t.close()
    assert kinds(open_store()) == []


# --- hole 3: the slip is the folder's, never an archive's ---------------------------------------------------------

def test_an_import_is_not_held_against_the_folders_slip(open_store, tmp_path):
    archive, got = exported(open_store, tmp_path)
    x = open_store("x")
    fill(x, [AFTER])
    x.close()
    for f in (LOG, JUDGEMENTS):
        (tmp_path / "x" / f).unlink()  # emptied; its slip still remembers the lines
    t = open_store("x")
    assert [f["kind"] for f in findings(t)] == [EMPTIED]  # said (I177), and the folder is still empty: it takes an import
    out = t.restore(*read_archive(archive)[:2])
    assert out["events"] == len(got[LOG])
    # the finding about the folder goes along: into a seal after the archive's lines, and into the reply
    assert [f["kind"] for f in seals(tmp_path / "x")[-1]["found"]] == [EMPTIED]
    assert [f["kind"] for f in unseen(t)] == [EMPTIED] and waiting_for_a_seal(t) == []
    assert "before this import" in out["note"].lower() and COMMAND in out["note"] and "it was made from" not in out["note"]
    t.close()
    u = open_store("x")
    assert kinds(u) == [] and end(u) is None  # the slip now describes the archive's lines: the import is no `end`
    assert [f["kind"] for f in unseen(u)] == [EMPTIED]


# --- the switch ---------------------------------------------------------------------------------------------------

def test_with_seals_off_no_slip_is_written(open_store, tmp_path):
    s = open_store(seals=False)
    fill(s)
    s.close()
    assert not slip(tmp_path / "m").exists()


def test_seals_off_removes_the_slip_so_turning_them_on_is_not_a_false_end(open_store, tmp_path):
    """Off, then on, is an upgrade: what was written while off is not vouched for, which the start says as it does for
    any records with no slip, and the next seal covers it."""
    stopped(open_store)
    s = open_store(seals=False)
    assert not slip(tmp_path / "m").exists()
    assert findings(s) == [] and s.notice() is None  # off: no slip is looked for
    s.ingest("s5", turns(["We decided to ship the importer on Friday."]), LATER)
    s.close()
    t = open_store()
    assert kinds(t) == [(UNCONFIRMED, None)] and end(t)  # what was written while off was not checked: said, not as an `end`
    assert findings(t)[0]["log"] == 2  # the turn and "Noted.": written while off, checked by nothing
    assert TestClient(create_app(t), base_url="http://127.0.0.1:7447").get("/v1/stats").json()["no_seals"] is False
    folder = tmp_path / "m"
    last = seals(folder)[-1]
    assert (last["log"]["lines"], last["judgements"]["lines"]) == (len(lines(folder / LOG)), len(lines(folder / JUDGEMENTS)) - 1)
