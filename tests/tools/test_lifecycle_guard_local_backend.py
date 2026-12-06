"""WB-1742: the lifecycle guard blocked ``bin/wb`` on the LOCAL backend.

A large executed script (``bin/wb`` is ~200 KB of Python) is tokenized as shell; every
slash-bearing token in command position becomes a "referenced script" that does not exist
locally. Each one then fell back to ``read_remote_script`` — on the local backend a second
``head -c`` of the very same host path — and after 64 of them the walk failed closed with
"remote reads at depth 1". On the local backend the host read IS the backend read, so no
remote read may be spent; remote backends keep the fail-closed budget.

Also pinned: ``cd X && ./script`` resolves ``./script`` against ``X`` (before, against the
session cwd only, so the executed script was never scanned at all).
"""

from __future__ import annotations

import json
import shlex

import pytest

from tools.terminal_tool_guards import gateway_lifecycle_block

_MISSING_MENTIONS = 70  # > _MAX_LIFECYCLE_SCAN_REMOTE_READS (64)


class _FakeEnv:
    """A backend whose ``execute`` is only reached by the guard's remote-read fallback."""

    def __init__(self, cwd: str) -> None:
        self.cwd = cwd
        self.calls: list[str] = []

    def execute(self, command: str, **_kwargs):
        self.calls.append(command)
        return {"returncode": 1, "output": ""}


@pytest.fixture(autouse=True)
def _supervised(monkeypatch):
    from tools import process_registry

    monkeypatch.setattr(process_registry, "_is_supervised_gateway_process", lambda: True)


def _project(tmp_path, body: str):
    project = tmp_path / "project"
    (project / "bin").mkdir(parents=True)
    tool = project / "bin" / "tool"
    tool.write_text(body, encoding="utf-8")
    tool.chmod(0o755)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    return project, elsewhere


def _mentions_script() -> str:
    lines = ["#!/usr/bin/env bash"]
    lines += [f"sub{i}/missing{i} --flag" for i in range(_MISSING_MENTIONS)]
    return "\n".join(lines) + "\n"


def _block(command: str, env: _FakeEnv, env_type: str, workdir=None):
    return gateway_lifecycle_block(
        command=command, env=env, env_type=env_type, cwd=env.cwd, workdir=workdir,
        session_key="wb1742-test-session",
    )


@pytest.mark.parametrize("start", ["project", "elsewhere"])
def test_local_backend_spends_no_remote_reads_on_missing_paths(tmp_path, start):
    project, elsewhere = _project(tmp_path, _mentions_script())
    env = _FakeEnv(str(project if start == "project" else elsewhere))

    assert _block(f"cd {shlex.quote(str(project))} && bin/tool --help", env, "local") is None
    assert _block("bin/tool --help", env, "local", workdir=str(project)) is None
    assert env.calls == []


def test_cd_target_resolves_executed_script(tmp_path):
    project, elsewhere = _project(tmp_path, "#!/usr/bin/env bash\nhermes gateway restart\n")
    env = _FakeEnv(str(elsewhere))

    blocked = _block(f"cd {shlex.quote(str(project))} && ./bin/tool", env, "local")
    assert blocked is not None
    assert "restart, stop, or uninstall the gateway" in json.loads(blocked)["error"]


def test_local_backend_still_fails_closed_for_unscannable_executed_script(tmp_path):
    project, elsewhere = _project(tmp_path, "#" * (1024 * 1024 + 1) + "\n")
    env = _FakeEnv(str(elsewhere))

    blocked = _block(f"cd {shlex.quote(str(project))} && bin/tool", env, "local")
    assert blocked is not None
    assert "could not scan" in json.loads(blocked)["error"]


def test_remote_backend_keeps_remote_read_budget_fail_closed(tmp_path):
    project, _elsewhere = _project(tmp_path, _mentions_script())
    env = _FakeEnv(str(project))

    blocked = _block("bin/tool --help", env, "ssh", workdir=str(project))
    assert blocked is not None
    assert "remote reads" in json.loads(blocked)["error"]
    assert len(env.calls) == 64
