"""Stamps on the HTTP API: every reply to a request with a nonce is stamped, a wrong request stamp is refused, and a
request with no stamp still works, unless the server requires stamps (serve --require-signed): then a request needs a
stamp, a time near the server's clock and a nonce that was not used before. The recipe agrees with the JS and shell callers on cli/test/fixtures/stamp-vectors.json."""
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from conftest import turns
from fastapi.testclient import TestClient

from spookling_memory import hooks
from spookling_memory.api import create_app
from spookling_memory.signing import NONCE, PROOF, TIME, WINDOW_S, Seen, reply_proof, request_proof
from spookling_memory.store import Busy

VECTORS = json.loads((Path(__file__).resolve().parents[2] / "cli" / "test" / "fixtures" / "stamp-vectors.json").read_text("utf-8"))
SECRET, OTHER = "ab" * 32, "cd" * 32
N = "0123456789abcdef0123456789abcdef"
JSON = {"content-type": "application/json"}


@pytest.mark.parametrize("v", VECTORS, ids=[v["name"] for v in VECTORS])
def test_vector(v):
    body = v["body"].encode("utf-8")
    got = (request_proof(v["secret"], v["method"], v["target"], v["nonce"], v["time"], body) if v["kind"] == "request"
           else reply_proof(v["secret"], v["nonce"], v["status"], v["pulse"], body))
    assert got == v["proof"]


@pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="the .sh hooks are for macOS and Linux")
def test_the_shell_hooks_compute_the_same_stamps():
    """hooks/local.sh builds HMAC-SHA256 from a plain sha256, so the secret is never on a command line (`ps` shows
    those to other users). The vectors hold it to the server's recipe, awkward key bytes included."""
    helper = str(Path(__file__).resolve().parents[2] / "hooks" / "local.sh")
    for v in VECTORS:
        args = ([v["secret"], v["method"], v["target"], v["nonce"], str(v["time"])] if v["kind"] == "request"
                else [v["secret"], v["nonce"], str(v["status"]), v["pulse"]])
        run = subprocess.run(["bash", "-c", f'. "$0" && spk_{v["kind"]}_proof "$@"', helper, *args],
                             input=v["body"].encode("utf-8"), capture_output=True, timeout=30)
        assert run.stdout.decode().strip() == v["proof"], (v["name"], run.stderr.decode())


def client(store, secret=SECRET):
    return TestClient(create_app(store, secret), base_url="http://127.0.0.1:7447")


def stamped(r, nonce=N, secret=SECRET) -> bool:
    """The reply carries the stamp this secret makes for its status, pulse header and exact bytes."""
    return r.headers.get(PROOF) == reply_proof(secret, nonce, r.status_code, r.headers.get(hooks.PULSE, ""), r.content)


def signed(method, target, body=b"", nonce=N, at="1796558400", secret=SECRET):
    return {NONCE: nonce, TIME: at, PROOF: request_proof(secret, method, target, nonce, at, body)}


def test_no_stamp_still_works_and_gets_none_back(open_store):
    c = client(open_store())
    r = c.get("/v1/stats")
    assert r.status_code == 200 and PROOF not in r.headers
    assert c.post("/v1/reset", json={}).status_code == 200  # plain curl, as the README shows


def test_a_nonce_alone_gets_a_stamped_reply(open_store):
    c = client(open_store())
    r = c.get("/v1/stats", headers={NONCE: N})
    assert r.status_code == 200 and stamped(r)
    assert not stamped(r, secret=OTHER), "another secret makes another stamp"
    assert not stamped(r, nonce="f" * 32), "the stamp is for this nonce only: an old reply cannot be replayed"
    assert PROOF not in c.get("/v1/stats", headers={NONCE: "not-hex"}).headers  # not a nonce: treated as none


def test_the_reply_stamp_covers_status_pulse_and_body():
    base = reply_proof(SECRET, N, 200, '{"facts":1}', b'{"a":1}')
    assert base != reply_proof(SECRET, N, 201, '{"facts":1}', b'{"a":1}')
    assert base != reply_proof(SECRET, N, 200, '{"facts":2}', b'{"a":1}')
    assert base != reply_proof(SECRET, N, 200, '{"facts":1}', b'{"a":2}')


def test_a_right_request_stamp_is_accepted(open_store):
    store = open_store()
    c = client(store)
    body = json.dumps({"id": "s1", "ts": "2024-05-22T10:00:00Z", "turns": turns(["I drive a Toyota Corolla, nothing fancy."])}).encode()
    r = c.post("/v1/ingest", content=body, headers={**JSON, **signed("POST", "/v1/ingest", body)})
    assert r.status_code == 200 and r.json() == {"logged": 2} and stamped(r)
    r = c.get("/v1/stats", headers=signed("GET", "/v1/stats"))
    assert r.status_code == 200 and r.json()["n_events"] == 2 and stamped(r)


@pytest.mark.parametrize("why, change", [
    ("another secret", lambda h, body: (signed("POST", "/v1/ingest", body, secret=OTHER), body)),
    ("the body was changed", lambda h, body: (h, body.replace(b"Corolla", b"Civic  "))),
    ("another path", lambda h, body: (signed("POST", "/v1/reset", body), body)),
    ("another time", lambda h, body: ({**h, TIME: "1"}, body)),
    ("another nonce", lambda h, body: ({**h, NONCE: "f" * 32}, body)),
    ("no nonce", lambda h, body: ({k: v for k, v in h.items() if k != NONCE}, body)),
    ("not a stamp", lambda h, body: ({**h, PROOF: "x"}, body)),
])
def test_a_wrong_request_stamp_is_refused_and_nothing_is_written(open_store, why, change):
    store = open_store()
    c = client(store)
    body = json.dumps({"id": "s1", "turns": turns(["I drive a Toyota Corolla, nothing fancy."])}).encode()
    headers, sent = change(signed("POST", "/v1/ingest", body), body)
    r = c.post("/v1/ingest", content=sent, headers={**JSON, **headers})
    assert r.status_code == 401, why
    assert len(store.mem.log.events) == 0, "nothing was logged"
    if NONCE in headers:
        assert stamped(r, nonce=headers[NONCE]), "the refusal is stamped too: the caller knows it is the real server"


def test_errors_are_stamped_too(open_store, monkeypatch):
    store = open_store()
    c = client(store)
    h = {NONCE: N}
    wrong_type = c.post("/v1/reset", content=b"{}", headers={**h, "content-type": "text/plain"})
    assert wrong_type.status_code == 415 and stamped(wrong_type)
    missing = c.get("/v1/nothing-here", headers=h)
    assert missing.status_code == 404 and stamped(missing)
    bad_body = c.post("/v1/ingest", content=b"{", headers={**h, **JSON})
    assert bad_body.status_code == 422 and stamped(bad_body)
    other_host = c.get("/v1/stats", headers={**h, "host": "evil.example"})
    assert other_host.status_code == 400 and stamped(other_host)

    def opening():
        raise Busy("still opening")

    monkeypatch.setattr(store, "stats", opening)
    busy = c.get("/v1/stats", headers=h)
    assert busy.status_code == 503 and busy.headers["retry-after"] and stamped(busy), "a caller must not take a busy server for an impostor"


def test_the_hook_reply_and_its_pulse_are_stamped(open_store, tmp_path):
    store = open_store()
    store.ingest("s1", turns(["I drive a Toyota Corolla, nothing fancy."]), "2024-05-22T10:00:00Z")
    c = client(store)
    body = json.dumps({"session_id": "s2", "cwd": str(tmp_path), "hook_event_name": "UserPromptSubmit",
                       "prompt": "What car do I drive?"}).encode()
    r = c.post("/v1/hook/user-prompt-submit", content=body, headers={**JSON, **signed("POST", "/v1/hook/user-prompt-submit", body)})
    assert r.status_code == 200 and "Toyota Corolla" in r.json()["hookSpecificOutput"]["additionalContext"]
    assert hooks.PULSE in r.headers and stamped(r)
    forged = reply_proof(SECRET, N, 200, '{"facts":99}', r.content)
    assert forged != r.headers[PROOF], "a changed pulse header no longer matches"


def test_without_a_secret_nothing_is_stamped_or_checked(open_store):
    c = client(open_store(), secret=None)  # create_app(store) as the older tests build it
    r = c.get("/v1/stats", headers={NONCE: N, TIME: "1", PROOF: "x"})
    assert r.status_code == 200 and PROOF not in r.headers


# --- serve --require-signed ---

INGEST = json.dumps({"id": "s1", "ts": "2024-05-22T10:00:00Z", "turns": turns(["I drive a Toyota Corolla, nothing fancy."])}).encode()


def strict(store):
    return TestClient(create_app(store, SECRET, require_signed=True), base_url="http://127.0.0.1:7447")


def now(offset: int = 0) -> str:
    """The time a caller sends: whole seconds, as text."""
    return str(int(time.time()) + offset)


def test_required_a_request_without_a_stamp_is_refused_and_nothing_is_done(open_store):
    store = open_store()
    c = strict(store)
    assert c.get("/v1/stats").status_code == 401  # plain curl
    assert c.get("/v1/export").status_code == 401  # the whole memory
    r = c.post("/v1/ingest", content=INGEST, headers=JSON)
    assert r.status_code == 401 and "stamped requests only" in r.json()["detail"] and PROOF not in r.headers
    assert len(store.mem.log.events) == 0
    r = c.get("/v1/stats", headers={NONCE: N})  # a nonce alone is not a stamp
    assert r.status_code == 401 and stamped(r), "the refusal is stamped: the caller knows it is the real server"


def test_required_a_stamped_request_is_taken_once(open_store):
    store = open_store()
    c = strict(store)
    headers = {**JSON, **signed("POST", "/v1/ingest", INGEST, at=now())}
    r = c.post("/v1/ingest", content=INGEST, headers=headers)
    assert r.status_code == 200 and r.json() == {"logged": 2} and stamped(r)
    again = c.post("/v1/ingest", content=INGEST, headers=headers)  # the same bytes, as a program that recorded them sends them
    assert again.status_code == 401 and "used before" in again.json()["detail"] and stamped(again)
    assert len(store.mem.log.events) == 2
    fresh = c.get("/v1/stats", headers=signed("GET", "/v1/stats", nonce="1" * 32, at=now()))
    assert fresh.status_code == 200 and fresh.json()["n_events"] == 2 and stamped(fresh, nonce="1" * 32)


@pytest.mark.parametrize("why, at", [
    ("recorded long ago", lambda: now(-2 * WINDOW_S)),
    ("from a clock far ahead", lambda: now(2 * WINDOW_S)),
    ("no time", lambda: ""),
    ("not a number", lambda: "soon"),
    ("not whole seconds", lambda: now() + ".5"),
])
def test_required_a_time_far_from_the_clock_is_refused(open_store, why, at):
    store = open_store()
    c = strict(store)
    headers = {**JSON, **signed("POST", "/v1/ingest", INGEST, at=at())}  # the stamp itself is right
    r = c.post("/v1/ingest", content=INGEST, headers=headers)
    assert r.status_code == 401 and "clock" in r.json()["detail"], why
    assert stamped(r) and len(store.mem.log.events) == 0


def test_required_a_wrong_stamp_does_not_use_up_the_nonce(open_store):
    """Only a request with the right stamp is remembered: a program without the secret cannot make the server refuse
    the real caller's next request, or fill its memory with nonces."""
    c = strict(open_store())
    at = now()
    assert c.get("/v1/stats", headers=signed("GET", "/v1/stats", at=at, secret=OTHER)).status_code == 401
    assert c.get("/v1/stats", headers=signed("GET", "/v1/stats", at=at)).status_code == 200


def test_not_required_the_time_and_the_nonce_are_not_checked(open_store):
    """Off (the default) any program may call without a stamp, so refusing a repeat would protect nothing, and a
    clock that is off (WSL beside Windows after sleep) must not switch memory off."""
    c = client(open_store())
    headers = signed("GET", "/v1/stats", at="1")
    assert [c.get("/v1/stats", headers=headers).status_code for _ in range(2)] == [200, 200]


def test_seen_keeps_a_nonce_for_as_long_as_its_request_could_come_again():
    clock = [1_000_000.0]
    seen = Seen(window=300, clock=lambda: clock[0])
    assert seen.refuse(N, "1000300") is None  # stamped by a clock 300 s ahead: just inside the window
    assert "used before" in seen.refuse(N, "1000300")
    clock[0] += 600  # the last second at which that time is still inside the window
    assert "used before" in seen.refuse(N, "1000300")
    clock[0] += 1
    assert "clock" in seen.refuse(N, "1000300")  # from here the time alone refuses it, so the nonce may go
    assert seen.refuse("2" * 32, "1000601") is None
    assert seen.nonces == {"2" * 32}, "old nonces are dropped: the set does not grow for ever"


def test_stats_say_whether_stamps_are_required(open_store):
    """`spookling status`, init and update read it there, so a restart by the wizard keeps the setting."""
    assert client(open_store("open")).get("/v1/stats").json()["require_signed"] is False
    r = strict(open_store("strict")).get("/v1/stats", headers=signed("GET", "/v1/stats", at=now()))
    assert r.status_code == 200 and r.json()["require_signed"] is True


def test_required_needs_a_secret(open_store):
    with pytest.raises(ValueError, match="secret"):
        create_app(open_store(), None, require_signed=True)


def test_the_serve_flag_reaches_the_server(monkeypatch):
    import spookling_memory
    from spookling_memory import api, subscription

    calls = []
    monkeypatch.setattr(subscription, "adapter", lambda *a: {})  # the real one sets a process-wide model backend
    monkeypatch.setattr(api, "serve", lambda folder, port, **kw: calls.append(kw))
    spookling_memory.main(["serve", "--folder", "x"])
    spookling_memory.main(["serve", "--folder", "x", "--require-signed"])
    spookling_memory.main(["serve", "--folder", "x", "--model-ingest"])
    spookling_memory.main(["serve", "--folder", "x", "--no-seals"])
    off = {"require_signed": False, "model_ingest": False, "seals": True}
    assert calls == [off, off | {"require_signed": True}, off | {"model_ingest": True}, off | {"seals": False}]
