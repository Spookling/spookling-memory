"""The address file: where a server listens and the secret that proves it, private to the user; the port fallback;
and the server's watch on its own file (a file that is gone or changed is put back and reported)."""
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from spookling_memory import address, client, hooks
from spookling_memory.api import HOST, create_app


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A home of its own: the real ~/.spookling is never touched."""
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("USERPROFILE", str(h))
    return h


def test_the_file_says_where_and_who(home, tmp_path):
    folder = tmp_path / "proj" / ".memory"
    folder.mkdir(parents=True)
    info = address.write(folder, 7447)
    dest = address.path(folder)
    assert dest.parent == home / ".spookling" / "servers"
    assert json.loads(dest.read_text(encoding="utf-8")) == info == address.read(folder)
    assert info["v"] == 1 and info["port"] == 7447 and info["pid"] == os.getpid()
    assert info["model_ingest"] is False and address.write(folder, 7447, model_ingest=True)["model_ingest"] is True
    info = address.write(folder, 7447)
    assert len(bytes.fromhex(info["secret"])) == 32
    assert abs(info["started"] - time.time()) < 5
    assert os.path.samefile(info["folder"], folder)
    assert not list(dest.parent.glob("*.tmp")), "the temp file is gone"


def test_a_new_secret_each_start(home, tmp_path):
    a, b = address.write(tmp_path, 7447), address.write(tmp_path, 7447)
    assert a["secret"] != b["secret"]


def test_one_file_per_folder_however_it_is_spelled(home, tmp_path):
    folder = tmp_path / "Proj" / ".memory"
    folder.mkdir(parents=True)
    other = tmp_path / "other"
    other.mkdir()
    spellings = [folder, Path(str(folder) + os.sep), folder / ".." / ".memory", os.path.relpath(folder)]
    if os.name == "nt":
        spellings += [Path(str(folder).upper()), Path(str(folder).replace("\\", "/"))]
    assert {address.ident(s) for s in spellings} == {address.ident(folder)}
    assert address.ident(other) != address.ident(folder)


@pytest.mark.skipif(os.name == "nt", reason="Windows keeps the user profile private by its own rules, not by mode bits")
def test_only_the_user_can_read_it(home, tmp_path):
    address.write(tmp_path, 7447)
    dest = address.path(tmp_path)
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    assert stat.S_IMODE(dest.parent.stat().st_mode) == 0o700


def test_remove_takes_only_its_own_file(home, tmp_path):
    mine = address.write(tmp_path, 7447)
    newer = address.write(tmp_path, 7448)  # a later server for the same folder
    address.remove(tmp_path, mine["secret"])
    assert address.read(tmp_path) == newer
    address.remove(tmp_path, newer["secret"])
    assert address.read(tmp_path) is None
    address.remove(tmp_path, newer["secret"])  # already gone: no error


def test_a_broken_file_reads_as_none(home, tmp_path):
    address.write(tmp_path, 7447)
    address.path(tmp_path).write_text("{not json", encoding="utf-8")
    assert address.read(tmp_path) is None
    address.path(tmp_path).write_text("[1, 2]", encoding="utf-8")
    assert address.read(tmp_path) is None


def test_a_free_port_is_taken_as_asked():
    with socket.socket() as probe:
        probe.bind((HOST, 0))
        free = probe.getsockname()[1]
    s = address.bind(HOST, free)
    try:
        assert s.getsockname() == (HOST, free)
    finally:
        s.close()


def test_a_busy_port_falls_back_to_a_free_one():
    with socket.socket() as other:  # some other program holds the port
        other.bind((HOST, 0))
        other.listen()
        busy = other.getsockname()[1]
        s = address.bind(HOST, busy)
        try:
            got = s.getsockname()[1]
            assert got != busy and got > 0
        finally:
            s.close()


def test_the_port_takes_connections_as_soon_as_it_is_held():
    """serve() writes the address file right after bind(), before uvicorn runs: a caller that reads the file at once
    must get a connection (it waits in the backlog), not a refusal."""
    s = address.bind(HOST, 0)
    try:
        with socket.create_connection(s.getsockname(), timeout=5):  # nothing accepts yet, and it still connects
            pass
    finally:
        s.close()


def test_nobody_else_can_bind_the_port_it_holds():
    s = address.bind(HOST, 0)
    try:
        with socket.socket() as thief:
            thief.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            with pytest.raises(OSError):
                thief.bind(s.getsockname())
    finally:
        s.close()


SERVE = """
import sys
from conftest import Stub, TAGS
from spookling_memory.api import serve
serve(sys.argv[1], int(sys.argv[2]), triage=Stub(TAGS), **({"watch_s": float(sys.argv[3])} if len(sys.argv) > 3 else {}))
"""


def test_serve_on_a_busy_port_writes_the_port_it_got_and_cleans_up(home, tmp_path):
    """The T02 scene: another program holds the usual port. The server still starts, and says where."""
    folder = tmp_path / ".memory"
    with socket.socket() as other:
        other.bind((HOST, 0))
        other.listen()
        busy = other.getsockname()[1]
        env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), "PYTHONPATH": str(Path(__file__).parent)}
        proc = subprocess.Popen([sys.executable, "-c", SERVE, str(folder), str(busy)], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            info = None
            for _ in range(200):
                info = address.read(folder)
                if info or proc.poll() is not None:
                    break
                time.sleep(0.1)
            assert info, f"no address file; the server said: {proc.stdout.read() if proc.poll() is not None else '(running)'}"
            assert info["port"] != busy
            with socket.create_connection((HOST, info["port"]), timeout=5):
                pass  # it listens where the file says
            # ... and answers there as itself. Only then is it stopped: a stop that lands before uvicorn has taken the
            # signals over is a kill (no clean-up, the file stays and names a dead pid), not the clean stop meant below.
            for _ in range(200):
                try:
                    client.request("GET", "/v1/stats", folder=folder, reply_s=10)  # 200, or 503 while the folder opens
                    break
                except client.NoServer:
                    time.sleep(0.1)
            else:
                pytest.fail("the server never answered a stamped request")
        finally:
            proc.terminate()
            proc.wait(20)
            if info and info["pid"] != proc.pid:  # a venv's python on Windows is a launcher: the server is its child
                try:
                    os.kill(info["pid"], signal.SIGTERM)
                except OSError:
                    pass
    if os.name != "nt":  # terminate() is a kill on Windows: no clean stop to test there
        assert address.read(folder) is None, "a clean stop removes the file"


# ---- the watch: the server looks at its own file, puts it back, and says so ----

class Log:
    def __init__(self):
        self.lines = []

    def warning(self, msg, *args):
        self.lines.append(msg % args)


def watched(folder, **kw):
    """A server's file for `folder` and the watch on it, as serve() sets them up: (watch, the file's content, its log)."""
    info, log = address.write(folder, 7447), Log()
    return address.Watch(folder, info, log=log, **kw), info, log


def test_the_watch_confirms_an_untouched_file(home, tmp_path):
    w, info, log = watched(tmp_path, clock=lambda: 2_000_000_000.0)
    w.check()
    assert address.read(tmp_path) == {**info, "seen": 2_000_000_000.0}, "the same file, plus when it was last confirmed"
    w.check()  # its own `seen` is not somebody else's change
    assert w.report() == [] and w.tell() is None and log.lines == []
    assert address.live(address.load(address.path(tmp_path))), "callers still take it for a live server's file"


def test_a_removed_file_is_put_back_and_the_user_is_told_once(home, tmp_path):
    w, info, log = watched(tmp_path)
    address.path(tmp_path).unlink()
    w.check()
    back = address.read(tmp_path)
    assert {k: back[k] for k in info} == info, "the same port and secret: the hooks carry on"
    assert [a["what"] for a in w.report()] == ["its address file was removed"] and w.report()[0]["at"].endswith("Z")
    assert len(log.lines) == 1 and "removed" in log.lines[0] and "back in place" in log.lines[0]
    said = w.tell()
    assert "its address file was removed" in said and "server.log" in said and "spookling status" in said
    assert w.tell() is None, "said once"
    w.check()
    assert len(w.report()) == 1, "back in place: nothing new to say"


def test_a_forged_file_is_put_back_and_no_secret_is_ever_shown(home, tmp_path):
    w, info, log = watched(tmp_path)
    forged = {**info, "port": 6666, "secret": "ee" * 32}  # another program's port and its own secret
    address.path(tmp_path).write_text(json.dumps(forged), encoding="utf-8")
    w.check()
    back = address.read(tmp_path)
    assert back["port"] == 7447 and back["secret"] == info["secret"]
    assert w.report()[0]["what"] == "its address file was changed by another program (port, secret)"
    address.path(tmp_path).write_text("{not json", encoding="utf-8")
    w.check()
    assert address.read(tmp_path)["secret"] == info["secret"]
    assert w.report()[1]["what"] == "its address file was replaced by one that cannot be read"
    said = w.tell()
    assert "cannot be read" in said and "(1 more in the log)" in said
    shown = said + json.dumps(w.report()) + "".join(log.lines)
    assert info["secret"] not in shown and "ee" * 32 not in shown


def test_at_start_a_file_that_names_another_running_program_is_reported(home, tmp_path):
    """This server holds the folder's lock, so a live process named by the folder's file is not a server for it."""
    other = {"v": 1, "port": 6666, "pid": os.getppid(), "secret": "ee" * 32, "started": time.time(), "folder": address.real(tmp_path)}
    info = address.write(tmp_path, 7447)
    w = address.Watch(tmp_path, info, before=other)
    assert "named another running program" in w.report()[0]["what"]
    assert f"pid {os.getppid()}, port 6666" in w.tell()
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    # nothing to say: no file was there, the file of a server that stopped, or (pids come round) this very pid
    for before in (None, {**other, "pid": gone.pid}, {**other, "pid": os.getpid()}):
        assert address.Watch(tmp_path, info, before=before).report() == []


def test_a_closed_watch_removes_its_file_and_does_not_bring_it_back(home, tmp_path):
    w, _, _ = watched(tmp_path)
    w.close()
    assert address.read(tmp_path) is None
    w.check()  # a look that was already on its way when the server stopped
    assert address.read(tmp_path) is None and w.report() == []


def test_a_closed_watch_leaves_a_newer_servers_file(home, tmp_path):
    w, _, _ = watched(tmp_path)
    newer = address.write(tmp_path, 7448)
    w.close()
    assert address.read(tmp_path) == newer


def test_a_file_that_cannot_be_written_back_is_tried_again_at_the_next_look(home, tmp_path, monkeypatch):
    """On Windows a reader that holds the file open makes the replace fail: no finding, and the next look writes it."""
    w, info, log = watched(tmp_path)
    real_put = address._put

    def held(dest, data):
        raise PermissionError("a reader holds it open")

    monkeypatch.setattr(address, "_put", held)
    w.check()
    assert w.report() == [] and "could not be written" in log.lines[0]
    assert address.read(tmp_path) == info
    monkeypatch.setattr(address, "_put", real_put)
    w.check()
    assert address.read(tmp_path)["seen"] and w.report() == []


def test_stats_and_the_next_prompt_say_what_the_watch_found(home, open_store):
    store = open_store()
    w, info, _ = watched(store.folder)
    c = TestClient(create_app(store, info["secret"], watch=w), base_url="http://127.0.0.1:7447")
    prompt = {"session_id": "s", "hook_event_name": "UserPromptSubmit", "prompt": "What car do I drive?"}
    assert c.get("/v1/stats").json()["address_alerts"] == []
    assert hooks.PULSE not in c.post("/v1/hook/user-prompt-submit", json=prompt).headers  # nothing on record, nothing to say

    address.path(store.folder).unlink()
    w.check()
    alerts = c.get("/v1/stats").json()["address_alerts"]
    assert [a["what"] for a in alerts] == ["its address file was removed"]
    r = c.post("/v1/hook/user-prompt-submit", json=prompt)
    assert r.status_code == 200 and r.json() == {}, "nothing is added to what the model reads"
    assert "its address file was removed" in json.loads(r.headers[hooks.PULSE])["alert"]
    assert hooks.PULSE not in c.post("/v1/hook/user-prompt-submit", json=prompt).headers, "the user is told once"
    assert c.get("/v1/stats").json()["address_alerts"] == alerts, "status keeps showing it"
    assert TestClient(create_app(store), base_url="http://127.0.0.1:7447").get("/v1/stats").json()["address_alerts"] == []


def test_a_running_server_puts_its_file_back_and_reports_it(home, tmp_path):
    """End to end, a real `serve`: its file is deleted under it. Within a look it is back with the same secret, and
    the server's stats, asked as the tools ask (found through the file, stamped), say what happened."""
    folder = tmp_path / ".memory"
    with socket.socket() as probe:
        probe.bind((HOST, 0))
        free = probe.getsockname()[1]
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), "PYTHONPATH": str(Path(__file__).parent)}
    proc = subprocess.Popen([sys.executable, "-c", SERVE, str(folder), str(free), "0.3"], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def wait_for(what, tries=200):
        for _ in range(tries):
            got = what()
            if got or proc.poll() is not None:
                return got
            time.sleep(0.1)
        return None

    info = None
    try:
        info = wait_for(lambda: address.read(folder))
        assert info, f"no address file; the server said: {proc.stdout.read() if proc.poll() is not None else '(running)'}"
        assert wait_for(lambda: (address.read(folder) or {}).get("seen")), "the first look confirms the file"
        address.path(folder).unlink()
        back = wait_for(lambda: address.read(folder))
        assert back and back["secret"] == info["secret"] and back["port"] == info["port"]

        def stats():
            try:
                status, body, _ = client.request("GET", "/v1/stats", folder=folder, reply_s=10)
            except client.NoServer:
                return None
            return json.loads(body) if status == 200 else None  # 503 while the folder opens

        got = wait_for(stats)
        assert got and [a["what"] for a in got["address_alerts"]] == ["its address file was removed"]
    finally:
        proc.terminate()
        proc.wait(20)
        if info and info["pid"] != proc.pid:  # a venv's python on Windows is a launcher: the server is its child
            try:
                os.kill(info["pid"], signal.SIGTERM)
            except OSError:
                pass
