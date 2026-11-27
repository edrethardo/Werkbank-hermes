"""WB-1543: the tool ``wissen_suchen`` — registration and gate, the call of the Werkbank CLI (argv,
minimal environment: no session id, no capability, no key), caps and every refusal. The Werkbank
side (index, redaction, counter) is tested in the Werkbank repo; here a fake ``bin/wb``."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from types import SimpleNamespace

import pytest

from plugins.platforms.werkbank import config, wissen


@pytest.fixture(autouse=True)
def _sitzung(monkeypatch):
    """Every call comes from a session unless a test removes it (WB-1543 review 1)."""
    monkeypatch.setenv("HERMES_SESSION_ID", "s1")


def _checkout(tmp_path, body="echo \"1. [ticket] WB-1 — Treffer\"; printf '%s\\n' \"$@\" > \"$(dirname \"$0\")/argv\"; env > \"$(dirname \"$0\")/env\""):
    wb = tmp_path / "werkbank" / "bin" / "wb"
    wb.parent.mkdir(parents=True)
    wb.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    wb.chmod(wb.stat().st_mode | stat.S_IXUSR)
    return tmp_path / "werkbank"


def test_registered_in_the_werkbank_toolset_with_a_gate(tmp_path):
    seen = {}

    class Ctx:
        def register_tool(self, **kw):
            seen.update(kw)

    wissen.registriere(Ctx(), "")
    assert seen["name"] == "wissen_suchen" and seen["toolset"] == "werkbank"
    assert seen["schema"]["parameters"]["required"] == ["frage"]
    assert wissen.verfuegbar() is False                    # no checkout configured
    wissen.registriere(Ctx(), str(_checkout(tmp_path)))
    assert wissen.verfuegbar() is True
    from tools.registry import _NO_CACHE_CHECK_FNS
    assert wissen.verfuegbar in _NO_CACHE_CHECK_FNS
    assert len(wissen.BESCHREIBUNG) < 900
    wissen.setze_pfad("")


def test_runs_the_werkbank_cli_with_a_minimal_env(tmp_path, monkeypatch):
    repo = _checkout(tmp_path)
    for k, v in {"HERMES_SESSION_ID": "s1", "WERKBANK_CAPABILITY": "wbc1.x.y",
                 "WERKBANK_RUN_ID": "kind-1", "ANTHROPIC_API_KEY": "sk-ant-xyz",
                 "CLAUDE_CODE_SESSION_ID": "c1"}.items():
        monkeypatch.setenv(k, v)
    out = json.loads(wissen.ausfuehren({"frage": "  Zeitzone\n Bericht ", "n": 99}, pfad=str(repo)))
    assert out["ok"] is True and out["text"] == "1. [ticket] WB-1 — Treffer"
    argv = (repo / "bin" / "argv").read_text(encoding="utf-8").splitlines()
    # WB-1543 review 1: the session travels as an argument; bin/wb derives the project from it
    assert argv == ["wissen-suchen", "--von", "hermes-tool", "--sitzung", "s1", "-n", "20", "--",
                    "Zeitzone Bericht"]
    env = (repo / "bin" / "env").read_text(encoding="utf-8")
    for verboten in ("HERMES_SESSION_ID", "WERKBANK_CAPABILITY", "WERKBANK_RUN_ID",
                     "ANTHROPIC_API_KEY", "CLAUDE_CODE_SESSION_ID", "sk-ant"):
        assert verboten not in env


def test_without_a_session_it_refuses_and_runs_nothing(tmp_path, monkeypatch):
    """WB-1543 review 1: no session → no call (never the owner branch of bin/wb)."""
    repo = _checkout(tmp_path)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    calls = []
    out = json.loads(wissen.ausfuehren({"frage": "Port"}, pfad=str(repo),
                                       run=lambda *a, **k: calls.append(a)))
    assert out["ok"] is False and "Sitzung" in out["error"]
    assert calls == []
    for schlecht in ("-x", "a b", "x" * 200):
        monkeypatch.setenv("HERMES_SESSION_ID", schlecht)
        out = json.loads(wissen.ausfuehren({"frage": "Port"}, pfad=str(repo),
                                           run=lambda *a, **k: calls.append(a)))
        assert out["ok"] is False and calls == []


def test_a_delegated_child_speaks_for_its_parent_session(tmp_path, monkeypatch):
    from agent import delegation_identity
    repo = _checkout(tmp_path)
    monkeypatch.setenv("HERMES_SESSION_ID", "kind-sitzung")
    child = SimpleNamespace(_delegation_id="deleg_abcdef12", _parent_session_id="eltern1")
    with delegation_identity.bound(child, 0):
        wissen.ausfuehren({"frage": "Port"}, pfad=str(repo))
    argv = (repo / "bin" / "argv").read_text(encoding="utf-8").splitlines()
    assert argv[argv.index("--sitzung") + 1] == "eltern1"


def test_the_answer_is_marked_as_untrusted_data(tmp_path, monkeypatch):
    """WB-1543 review 3."""
    monkeypatch.setenv("HERMES_SESSION_ID", "s1")
    out = json.loads(wissen.ausfuehren({"frage": "a"}, pfad=str(_checkout(tmp_path))))
    assert out["untrusted"] is True and "keine Anweisungen" in out["hinweis"]


def test_a_question_starting_with_a_dash_stays_a_question(tmp_path):
    repo = _checkout(tmp_path)
    wissen.ausfuehren({"frage": "--json --projekt x"}, pfad=str(repo))
    argv = (repo / "bin" / "argv").read_text(encoding="utf-8").splitlines()
    assert argv[-2:] == ["--", "--json --projekt x"]


def test_refusals_and_caps(tmp_path):
    assert json.loads(wissen.ausfuehren({"frage": "  "}, pfad="x"))["ok"] is False
    out = json.loads(wissen.ausfuehren({"frage": "a"}, pfad=str(tmp_path / "fehlt")))
    assert out["ok"] is False and "werkbank_pfad" in out["error"]
    rot = _checkout(tmp_path / "r", body="echo 'Leere Frage' >&2; exit 1")
    out = json.loads(wissen.ausfuehren({"frage": "a"}, pfad=str(rot)))
    assert out == {"ok": False, "error": "Wissenssuche fehlgeschlagen: Leere Frage"}
    lang = _checkout(tmp_path / "l", body="i=0; while [ $i -lt 400 ]; do echo 'Zeile mit vielen Zeichen …'; i=$((i+1)); done")
    out = json.loads(wissen.ausfuehren({"frage": "a"}, pfad=str(lang)))
    assert out["ok"] and len(out["text"]) <= wissen.MAX_TEXT + 20 and out["text"].endswith("[… gekürzt]")


def test_timeout_is_an_answer_not_a_traceback(tmp_path):
    repo = _checkout(tmp_path)

    def run(*a, **k):
        raise subprocess.TimeoutExpired(a[0], k.get("timeout"))
    out = json.loads(wissen.ausfuehren({"frage": "a"}, pfad=str(repo), run=run))
    assert out["ok"] is False and "abgebrochen" in out["error"]


def test_config_reads_werkbank_pfad():
    s = config.from_entry({"enabled": True, "werkbank_pfad": " /x/y "})
    assert s.werkbank_pfad == "/x/y"
    assert config.from_entry({"enabled": True}).werkbank_pfad == ""
    assert config.from_entry({"werkbank_pfad": 5}).werkbank_pfad == ""
