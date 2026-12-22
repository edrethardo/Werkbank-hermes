"""WB-1801: ``user.dropped`` frees a board message's id and files; the misplaced ``enabled`` warning."""

from __future__ import annotations

import base64
import logging

import pytest

from werkbank_testkit import FakeHost, KEY_SESSION, SID, call, core_event, running_server, session_path

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
PLUGIN = "platforms/werkbank"


@pytest.fixture
def srv(tmp_path):
    s = running_server(tmp_path, FakeHost())
    call(s.port, "GET", f"/v1/resolve?session_id={SID}", s.key)
    yield s
    s.server.stop()


def _send(s, cmid, **extra):
    return call(s.port, "POST", session_path("messages"), s.key, {"text": "hallo", "client_message_id": cmid, **extra})


def _dropped(s, seq, cmid, origin=PLUGIN):
    s.buffers.on_event(core_event(seq, "user.dropped", {"client_message_id": cmid, "reason": "reset"},
                                  id_=cmid, origin=origin))


def test_a_dropped_message_may_be_sent_again_with_its_file(srv):
    up = call(srv.port, "POST", session_path("uploads"), srv.key,
              {"name": "bild.png", "data": base64.b64encode(PNG).decode("ascii")})[1]["upload_id"]
    assert _send(srv, "wb-1", attachments=[up])[0] == 200
    assert _send(srv, "wb-1")[0] == 409
    _dropped(srv, 1, "wb-1")
    assert _send(srv, "wb-1", attachments=[up])[0] == 200
    assert len(srv.host.injected) == 2


def test_the_snapshot_no_longer_shows_a_dropped_message_as_waiting(srv):
    for n, cmid in enumerate(("wb-1", "wb-2"), 1):
        srv.buffers.on_event(core_event(n, "user.message", {"delivery": "eingereiht", "text": cmid,
                                                            "client_message_id": cmid}, id_=cmid, origin=PLUGIN))
    _dropped(srv, 3, "wb-1")
    snap = call(srv.port, "GET", session_path("snapshot"), srv.key)[1]
    assert [m["id"] for m in snap["messages"]] == ["wb-2"]


def test_another_plugins_drop_frees_nothing(srv):
    assert _send(srv, "wb-1")[0] == 200
    _dropped(srv, 1, "wb-1", origin="platforms/other")
    assert _send(srv, "wb-1")[0] == 409


@pytest.mark.parametrize("entries,warns,enabled", [
    ("    platforms/werkbank:\n      enabled: true\n", True, False),
    ("    platforms/werkbank:\n      enabled: true\n    werkbank:\n      port: 8767\n", True, False),
    ("    platforms/werkbank:\n      enabled: true\n    werkbank:\n      enabled: false\n", False, False),
    ("    platforms/werkbank:\n      allow_gateway_injection: true\n", False, False),
])
def test_enabled_only_under_the_gate_entry_warns_and_stays_off(tmp_path, monkeypatch, caplog, entries, warns, enabled):
    from types import SimpleNamespace

    import plugins.platforms.werkbank as plugin
    from plugins.platforms.werkbank import config

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text("plugins:\n  entries:\n" + entries, encoding="utf-8")
    assert config.read(tmp_path).enabled is enabled
    monkeypatch.setattr(plugin, "in_gateway_process", lambda: True)
    monkeypatch.setattr(plugin, "_launch", lambda *_a, **_kw: pytest.fail("the server must stay off"))
    with caplog.at_level(logging.WARNING):
        plugin.register(SimpleNamespace(_manager=SimpleNamespace(home_path=tmp_path)))
    assert ("plugins.entries.werkbank.enabled: true" in caplog.text) is warns
