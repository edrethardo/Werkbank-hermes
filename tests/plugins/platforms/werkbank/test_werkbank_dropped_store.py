"""WB-1825: board messages the gateway dropped are kept by the plugin (``dropped.py``) — masked, bounded,
across a gateway restart and ``/new`` — and leave exactly once: sent again or discarded."""

from __future__ import annotations

import base64
import json
import os
import stat
import threading

import pytest

from agent import secret_intake as si
from werkbank_testkit import FakeHost, KEY_SESSION, SID, call, core_event, running_server, session_path

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
PLUGIN = "platforms/werkbank"
FAKE_GH = "ghp" + "_" + "FAKE0fake1FAKE2fake3FAKE4fake5FAKE6f"
KEY_OTHER = "agent:main:telegram:dm:4711:99"
SID_OTHER = "20261013_130000_fedcba"


class Board:
    """The plugin on one home; ``restart`` = a new gateway process (all memory gone)."""

    def __init__(self, home):
        self.home, self.host, self.seq = home, FakeHost(), 0
        self.srv = None
        self.restart()

    def restart(self, host=None):
        if self.srv is not None:
            self.srv.server.stop()
        self.host = host or self.host
        self.srv = running_server(self.home, self.host)
        self.seq = 0
        self.resolve()

    def resolve(self, sid=SID):
        assert self.call("GET", f"/v1/resolve?session_id={sid}")[0] == 200

    def call(self, method, path, body=None, key=None):
        return call(self.srv.port, method, path, self.srv.key if key is None else key, body)

    def send(self, cmid, text="hallo", **extra):
        return self.call("POST", session_path("messages"), {"text": text, "client_message_id": cmid, **extra})[0]

    def event(self, type_, cmid, payload, origin=PLUGIN, key=KEY_SESSION):
        self.seq += 1
        self.srv.buffers.on_event(core_event(self.seq, type_, {"client_message_id": cmid, **payload}, id_=cmid,
                                             origin=origin, key=key))

    def drop(self, cmid, reason="reset", **kw):
        self.event("user.dropped", cmid, {"reason": reason}, **kw)

    def held(self):
        return self.call("GET", session_path("snapshot"))[1]["dropped"]

    def ids(self):
        return [e["client_message_id"] for e in self.held()]

    def discard(self, cmid, **kw):
        return self.call("DELETE", session_path("dropped", cmid), **kw)

    def files(self):
        return sorted((self.home / "plugin-data" / "werkbank" / "dropped").glob("*"))

    def disk(self):
        return b"".join(p.read_bytes() for p in self.files())


@pytest.fixture
def board(tmp_path):
    si.store().clear()
    b = Board(tmp_path)
    yield b
    b.srv.server.stop()
    si.store().clear()


def test_the_snapshot_names_text_reason_time_and_files(board):
    assert board.held() == [] and board.files() == []
    up = board.call("POST", session_path("uploads"),
                    {"name": "bild.png", "data": base64.b64encode(PNG).decode("ascii")})[1]["upload_id"]
    assert board.send("wb-1", "Bitte prüfen", attachments=[up]) == 200
    assert board.held() == []
    board.drop("wb-1", "start_timeout")
    (entry,) = board.held()
    assert (entry["client_message_id"], entry["text"], entry["reason"]) == ("wb-1", "Bitte prüfen", "start_timeout")
    assert 0 < entry["ts"] <= entry["dropped_at"]
    (file,) = entry["attachments"]
    assert (file["id"], file["name"], file["kind"], file["available"]) == (up, "bild.png", "image", True)
    os.unlink(board.srv.uploads.file(KEY_SESSION, up)[0])
    assert board.held()[0]["attachments"][0]["available"] is False


def test_a_secret_never_reaches_the_store_or_the_snapshot(board, monkeypatch):
    monkeypatch.setattr(si, "enabled", lambda: True)
    assert board.send("wb-1", f"Token {FAKE_GH} hinterlegen") == 200
    board.drop("wb-1")
    assert board.held()[0]["text"] == "Token [GEHEIMNIS:github-token-1] hinterlegen"
    assert FAKE_GH.encode() not in board.disk()


def test_a_failed_masking_keeps_no_text(board, monkeypatch):
    def broken(*_a, **_kw):
        raise RuntimeError("scan")
    monkeypatch.setattr(si, "intake", broken)
    assert board.send("wb-1", f"Token {FAKE_GH}") == 200
    board.drop("wb-1")
    assert board.held()[0]["text"] is None
    assert FAKE_GH.encode() not in board.disk()


def test_it_survives_a_restart_and_new_in_owner_only_files(board):
    board.send("wb-1", "Bleib da")
    board.drop("wb-1")
    old = os.umask(0)
    try:
        board.send("wb-2", "Auch")
        board.drop("wb-2")
    finally:
        os.umask(old)
    (path,) = board.files()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert KEY_SESSION not in path.name
    host = FakeHost()                                            # /new: same chat, another session id
    host.sessions = {SID_OTHER: {"session_key": KEY_SESSION, "session_id": SID_OTHER, "platform": "telegram",
                                 "live": True}}
    if board.srv is not None:
        board.srv.server.stop()
    board.host, board.srv = host, running_server(board.home, host)
    board.resolve(SID_OTHER)
    assert [(e["client_message_id"], e["text"]) for e in board.held()] == [("wb-1", "Bleib da"), ("wb-2", "Auch")]


def test_sending_again_takes_it_out_once_for_every_device(board):
    board.send("wb-1")
    board.drop("wb-1")
    assert board.send("wb-1") == 200 and board.held() == []
    assert board.send("wb-1") == 409
    board.restart()                                              # the ids accepted in memory are gone
    assert board.held() == []
    assert board.send("wb-1") == 409, "the second device's card"
    assert len(board.host.injected) == 2
    assert b"hallo" not in board.disk()


def test_two_devices_at_once_start_one_turn(board):
    board.send("wb-1")
    board.drop("wb-1")
    gate, answers = threading.Barrier(6), []

    def click():
        gate.wait()
        answers.append(board.send("wb-1"))
    threads = [threading.Thread(target=click) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(answers) == [200] + [409] * 5 and len(board.host.injected) == 2


def test_a_refused_resend_keeps_it(board):
    board.send("wb-1")
    board.drop("wb-1", "error")
    board.host.inject_answer = False
    assert board.send("wb-1") == 503
    assert board.send("wb-1", attachments=["up_" + "0" * 24]) == 400
    assert [(e["client_message_id"], e["reason"]) for e in board.held()] == [("wb-1", "error")]
    board.host.inject_answer = True
    assert board.send("wb-1") == 200 and board.held() == []


def test_dropped_again_before_the_resend_was_answered(board):
    board.send("wb-1")
    board.drop("wb-1", "reset")
    inject = board.host.inject

    def dropped_at_once(key, text, cmid, **kw):
        out = inject(key, text, cmid, **kw)
        board.drop(cmid, "not_routed")
        return out
    board.host.inject = dropped_at_once
    assert board.send("wb-1", "neu") == 200
    assert [(e["reason"], e["text"]) for e in board.held()] == [("not_routed", "neu")]
    board.host.inject = inject
    assert board.send("wb-1") == 200 and board.held() == []


def test_a_gateway_that_dies_during_the_resend_loses_nothing(board):
    board.send("wb-1", "Wichtig")
    board.drop("wb-1", "reset")
    seen = {}

    def dies(key, text, cmid, **kw):
        seen["shown"], seen["disk"] = board.held(), {p.name: p.read_bytes() for p in board.files()}
        return True, True
    board.host.inject = dies
    assert board.send("wb-1", "Wichtig") == 200
    assert seen["shown"] == [], "on its way: no second device offers it"
    for name, data in seen["disk"].items():                      # the disk as the crash left it
        (board.home / "plugin-data" / "werkbank" / "dropped" / name).write_bytes(data)
    board.restart(FakeHost())
    assert [(e["text"], e["reason"]) for e in board.held()] == [("Wichtig", "error")]


def test_discard_is_final_and_guarded(board):
    up = board.call("POST", session_path("uploads"),
                    {"name": "bild.png", "data": base64.b64encode(PNG).decode("ascii")})[1]["upload_id"]
    board.send("wb-1", "Fort", attachments=[up])
    board.drop("wb-1")
    path = board.srv.uploads.file(KEY_SESSION, up)[0]
    board.host.sessions[SID_OTHER] = {"session_key": KEY_OTHER, "session_id": SID_OTHER, "platform": "telegram",
                                      "live": True}
    board.resolve(SID_OTHER)
    assert board.discard("wb-1", key="falsch")[0] == 401
    assert board.call("DELETE", session_path("dropped", "wb-1", key=KEY_OTHER))[0] == 404
    assert board.discard("wb-1", body={"x": 1})[0] == 400
    assert board.discard("bad id")[0] == 400
    assert board.discard("wb-2")[0] == 404
    assert board.ids() == ["wb-1"]
    assert board.discard("wb-1") == (200, {"discarded": "wb-1"})
    assert board.held() == [] and not os.path.exists(path) and b"Fort" not in board.disk()
    assert board.discard("wb-1")[0] == 404
    board.restart()
    assert board.held() == [] and board.send("wb-1") == 409
    assert len(board.host.injected) == 1


def test_only_this_plugins_drops_also_without_a_buffer(board):
    board.send("wb-1")
    board.drop("wb-1", origin="platforms/other")
    assert board.held() == []
    board.srv.buffers.max_sessions = 1
    board.srv.buffers.watch(KEY_OTHER, SID_OTHER, "telegram")     # evicts the chat from the ring buffers
    assert board.srv.buffers.get(KEY_SESSION) is None
    board.drop("wb-1")
    board.resolve()
    assert [e["text"] for e in board.held()] == ["hallo"]


def test_a_message_that_ran_after_all_leaves(board):
    for n in (1, 2):
        board.send(f"wb-{n}")
        board.drop(f"wb-{n}", "error")
    board.event("user.message", "wb-1", {"text": "hallo", "delivery": "turn"})
    assert board.ids() == ["wb-2"]
    board.host.messages = [{"id": 7, "role": "user", "content": "hallo", "timestamp": 1.0,
                            "display_metadata": {"client_message_id": "wb-2", "hermes_plugin_id": PLUGIN}}]
    assert board.ids() == []
    board.host.messages = []                                     # scrolled out of the history window
    assert board.ids() == []


def test_a_command_is_never_held(board):
    board.host.supports_commands = True
    assert board.send("wb-1", "/status") == 200
    assert board.held() == [] and board.files() == []


def test_count_size_and_age_are_bounded(tmp_path):
    from plugins.platforms.werkbank import dropped

    now = [1000.0]
    store = dropped.Dropped(tmp_path, clock=lambda: now[0])

    def add(n, text="x", key=KEY_SESSION):
        store.remember(key, f"wb-{n}", text, [])
        store.drop(key, f"wb-{n}", "reset")
        store.save(key)
    for n in range(dropped.MAX_ENTRIES + 5):
        add(n)
    ids = [e["client_message_id"] for e in store.public(KEY_SESSION)]
    assert len(ids) == dropped.MAX_ENTRIES and ids[0] == "wb-5"

    big = "ä" * 200_000
    for n in range(100, 104):
        add(n, big, KEY_OTHER)
    texts = [e["text"] for e in store.public(KEY_OTHER)]
    assert len(texts) == 4 and texts[-1] == big, "the newest stays whole, never cut"
    assert sum(len((t or "").encode()) for t in texts) <= dropped.MAX_TEXT_BYTES and texts[0] is None

    now[0] += dropped.MAX_AGE_S + 1
    assert store.public(KEY_SESSION) == [] and dropped.Dropped(tmp_path, clock=lambda: now[0]).public(KEY_OTHER) == []
    folder = tmp_path / "plugin-data" / "werkbank" / "dropped"
    assert big.encode() not in b"".join(p.read_bytes() for p in folder.glob("*")), "aged out of the disk too"

    for n in range(dropped.MAX_SESSIONS + 3):
        now[0] += 1
        add(1, "y", f"agent:main:telegram:dm:{n}")
    assert len(list(folder.glob("*.json"))) <= dropped.MAX_SESSIONS
    for n in range(dropped.MAX_PENDING + 5):
        store.remember("agent:x", f"p-{n}", "z", [])
    assert len(store._pending) == dropped.MAX_PENDING


def test_a_broken_file_or_a_symlink_is_no_store(tmp_path):
    from plugins.platforms.werkbank import dropped

    store = dropped.Dropped(tmp_path)
    store.remember(KEY_SESSION, "wb-1", "x", [])
    store.drop(KEY_SESSION, "wb-1", "reset")
    store.save(KEY_SESSION)
    (path,) = (tmp_path / "plugin-data" / "werkbank" / "dropped").glob("*.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps(data), encoding="utf-8")
    path.unlink()
    path.symlink_to(outside)
    assert dropped.Dropped(tmp_path).public(KEY_SESSION) == []
    path.unlink()
    for bad in ("{", "[]", json.dumps({**data, "items": [1, {"id": 5}, {"id": "bad id"}]})):
        path.write_text(bad, encoding="utf-8")
        assert dropped.Dropped(tmp_path).public(KEY_SESSION) == []
