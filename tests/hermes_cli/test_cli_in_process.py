"""A dispatched ``hermes chat -q`` runs its turn in its own process, never in the shared gateway (WB-1801).

The end-to-end tests start real ``hermes`` processes the way the Werkbank board does (same argv shape,
identity in the environment) against a local fake model whose only reply is one terminal call. In the
gateway that call saw no ticket, or the ticket of whichever worker had started the gateway.
"""

from __future__ import annotations

import inspect
import json
import os
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import cli_in_process

REPO = Path(__file__).resolve().parents[2]
PROBE = ("import json, os, sys\n"
         "names = ('WERKBANK_TICKET_ID', 'WERKBANK_RUN_ID', 'WERKBANK_CAPABILITY')\n"
         "json.dump({'env': {n: os.environ.get(n) for n in names}, 'cwd': os.getcwd()}, open(sys.argv[1], 'w'))\n")


class _Model(BaseHTTPRequestHandler):
    """Answers the prompt's ``<<<command>>>`` with one terminal call, then ``FERTIG``."""

    def log_message(self, *args):
        pass

    def _json(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._json({"object": "list", "data": [{"id": "fake-model", "object": "model", "context_length": 200000}]})

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = request.get("messages") or []
        asked = next((i for i in range(len(messages) - 1, -1, -1) if messages[i]["role"] == "user"), 0)
        command = re.search(r"<<<(.*?)>>>", str(messages[asked].get("content")), re.S) if messages else None
        answered = any(m["role"] == "tool" for m in messages[asked:])
        message, finish = {"role": "assistant", "content": "FERTIG"}, "stop"
        if command and request.get("tools") and not answered:
            message, finish = {"role": "assistant", "content": None, "tool_calls": [{
                "index": 0, "id": "call-1", "type": "function",
                "function": {"name": "terminal", "arguments": json.dumps({"command": command.group(1)})}}]}, "tool_calls"
        base = {"id": "fake", "created": 1, "model": "fake-model"}
        usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
        if not request.get("stream"):
            return self._json({**base, "object": "chat.completion", "usage": usage,
                               "choices": [{"index": 0, "message": message, "finish_reason": finish}]})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for choices in ([{"index": 0, "delta": message, "finish_reason": None}],
                        [{"index": 0, "delta": {}, "finish_reason": finish}]):
            frame = {**base, "object": "chat.completion.chunk", "choices": choices, "usage": usage}
            self.wfile.write(f"data: {json.dumps(frame)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")


@pytest.fixture
def board(tmp_path):
    """``start(ticket)`` -> a worker process started as the board starts one."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(
        "model:\n  default: fake-model\n  provider: custom\n"
        f"  base_url: http://127.0.0.1:{server.server_port}/v1\n  api_key: dummy\n  context_length: 200000\n"
        "security:\n  allow_lazy_installs: false\n", encoding="utf-8")
    (tmp_path / "probe.py").write_text(PROBE, encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    for argv in (["init", "-q", "-b", "main"],
                 ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "init"]):
        subprocess.run(["git", "-C", str(project), *argv], check=True)
    runtime = tmp_path / "run"
    runtime.mkdir(mode=0o700)
    base = {k: v for k, v in os.environ.items() if not k.startswith(("WERKBANK_", "HERMES_KANBAN", "TERMINAL_"))}
    base.update(HERMES_HOME=str(home), HERMES_GATEWAY_LOCK_DIR=str(tmp_path / "locks"), XDG_RUNTIME_DIR=str(runtime),
                XDG_STATE_HOME=str(tmp_path / "state"), HERMES_DISABLE_LAZY_INSTALLS="1", PYTHONPATH=str(REPO))
    procs = []

    def start(ticket):
        out = tmp_path / f"{ticket}.json"
        env = {**base, "WERKBANK_TICKET_ID": ticket, "WERKBANK_RUN_ID": f"run-{ticket}",
               "WERKBANK_CAPABILITY": f"cap-{ticket}"}
        proc = subprocess.Popen(
            [sys.executable, "-m", "hermes_cli.main", "--provider", "custom", "-m", "fake-model",
             "--worktree", "--in", str(project), "chat", "--continue", f"{ticket} title", "--create-if-missing",
             "--oneshot", "-q", f"## Ergebnis\n<<<{sys.executable} {tmp_path / 'probe.py'} {out}>>>"],
            cwd=project, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        procs.append(proc)
        return proc, out

    yield SimpleNamespace(start=start, home=home, project=project)
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    server.shutdown()
    server.server_close()


def _daemon_traces(home):
    return [name for name in ("gateway.lock", "gateway.pid", "gateway_state.json") if (home / name).exists()]


@pytest.mark.live_system_guard_bypass
def test_two_board_workers_keep_their_own_identity_worktree_and_process(board):
    runs = {ticket: board.start(ticket) for ticket in ("WB-1", "WB-2")}
    trees = set()
    for ticket, (proc, out) in runs.items():
        log, _ = proc.communicate(timeout=180)
        assert proc.returncode == 0, log
        seen = json.loads(out.read_text(encoding="utf-8"))
        assert seen["env"] == {"WERKBANK_TICKET_ID": ticket, "WERKBANK_RUN_ID": f"run-{ticket}",
                               "WERKBANK_CAPABILITY": f"cap-{ticket}"}
        trees.add(seen["cwd"])
        # The board's log parser: the prompt echo ends at this line, the answer is the last box.
        assert re.search(r"^Initializing agent\.\.\.\s*$", log, re.M), log
        assert re.search(r"╭─+\s*\S*\s*Hermes\b.*\n\s*FERTIG", log), log
    assert len(trees) == 2, trees
    assert all(Path(tree).parent == board.project / ".worktrees" for tree in trees), trees
    assert _daemon_traces(board.home) == []


@pytest.mark.parametrize("env", [{"WERKBANK_RUN_ID": "r"}, {"WERKBANK_CAPABILITY": "c"}, {"HERMES_CHAT_IN_PROCESS": "1"}])
def test_dispatched_run_is_in_process(monkeypatch, env):
    for name in cli_in_process.RUN_IDENTITY_ENV:
        monkeypatch.delenv(name, raising=False)
    assert cli_in_process.in_process_run() is False
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert cli_in_process.in_process_run() is True


def _parse(argv):
    from hermes_cli.main import _light_chat_parser
    return _light_chat_parser().parse_args(argv)


@pytest.mark.parametrize("argv", [["chat"], ["chat", "--tui", "-q", "x"], ["chat", "--safe-mode", "-q", "x"],
                                  ["chat", "--ignore-user-config", "-q", "x"]])
def test_unsupported_launch_is_refused_not_handed_to_the_gateway(monkeypatch, capsys, argv):
    from hermes_cli import gateway_chat_startup, main
    monkeypatch.setenv("WERKBANK_RUN_ID", "r")
    monkeypatch.setattr(gateway_chat_startup, "launch_gateway_chat", lambda args: pytest.fail("reached the gateway"))
    monkeypatch.setattr(main, "_launch_tui", lambda *a, **k: pytest.fail("reached the TUI"))
    with pytest.raises(SystemExit) as stopped:
        main.cmd_chat(_parse(argv))
    assert stopped.value.code == 2
    assert "dispatched run" in capsys.readouterr().err


def test_top_level_oneshot_is_refused(monkeypatch):
    from hermes_cli import gateway_chat_startup, main
    monkeypatch.setenv("WERKBANK_RUN_ID", "r")
    monkeypatch.setattr(gateway_chat_startup, "launch_gateway_chat", lambda args: pytest.fail("reached the gateway"))
    with pytest.raises(SystemExit) as stopped:
        main._run_oneshot_from_args(_parse(["-z", "x"]))
    assert stopped.value.code == 2


def test_gateway_started_from_a_worker_carries_no_run_identity(monkeypatch, tmp_path):
    import time
    from hermes_cli import gateway_runtime_start
    for name in cli_in_process.RUN_IDENTITY_ENV:
        monkeypatch.setenv(name, "of-this-run")
    seen = {}

    def popen(command, **kwargs):
        seen.update(kwargs["env"])
        return SimpleNamespace(pid=1)
    monkeypatch.setattr(gateway_runtime_start.subprocess, "Popen", popen)
    monkeypatch.setattr(gateway_runtime_start, "start_gateway_job", lambda *a, **k: None)
    gateway_runtime_start.spawn_unmanaged_gateway(tmp_path, deadline=time.monotonic() + 30)
    assert seen["HERMES_HOME"] == str(tmp_path)
    assert [name for name in seen if name in cli_in_process.RUN_IDENTITY_ENV] == []


def test_sandbox_config_selects_the_in_process_run(monkeypatch):
    """Its strict-Docker pin holds in this process only; a gateway turn ran the tools on the host."""
    from hermes_cli import main, sandbox_config
    for name in cli_in_process.RUN_IDENTITY_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sandbox_config, "load_sandbox_config", lambda path: object())
    monkeypatch.setattr(sandbox_config, "apply_sandbox_config", lambda cfg: None)
    try:
        main._apply_sandbox_config(_parse(["chat", "--sandbox-config", "f", "-q", "x"]))
        assert cli_in_process.in_process_run() is True
    finally:
        sandbox_config._reset_for_tests()
    assert cli_in_process.in_process_run() is False


def test_agent_call_fits_the_real_agent(monkeypatch):
    """Every kwarg ``_init_agent`` passes is one ``AIAgent`` takes or a listed gateway-only one."""
    import ast
    import textwrap
    from hermes_cli.cli_agent_setup_mixin import CLIAgentSetupMixin
    from run_agent import AIAgent
    tree = ast.parse(textwrap.dedent(inspect.getsource(CLIAgentSetupMixin._init_agent)))
    call = next(n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "AIAgent")
    passed = {kw.arg for kw in call.keywords}
    unknown = passed - set(inspect.signature(AIAgent.__init__).parameters) - set(cli_in_process._GATEWAY_ONLY_KWARGS)
    assert unknown == set()
