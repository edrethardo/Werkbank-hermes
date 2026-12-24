"""WB-1837: a refusal for an unknown working directory names the way out, not only the reason.

30 of 70 sessions ran into the same refusal at least twice, because the message said why the
script could not be read but not what to send instead.
"""

from __future__ import annotations

import json
import shlex
from pathlib import Path

import pytest

from cron.lifecycle_guard import GatewayLifecycleBlocked, check_gateway_lifecycle
from tools.terminal_tool_guards import gateway_lifecycle_block

_HINT = "Call the script by its absolute path, without a `cd` before it."


class _FakeEnv:
    def __init__(self, cwd: str) -> None:
        self.cwd = cwd

    def execute(self, command: str, **_kwargs):
        return {"returncode": 1, "output": ""}


@pytest.fixture(autouse=True)
def _supervised(monkeypatch):
    from tools import process_registry

    monkeypatch.setattr(process_registry, "_is_supervised_gateway_process", lambda: True)


@pytest.fixture
def tree(tmp_path):
    for name in ("cwd", "project"):
        (tmp_path / name).mkdir()
    return tmp_path


def _script(path: Path, body: str) -> Path:
    path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _error(command: str, cwd: Path) -> str | None:
    env = _FakeEnv(str(cwd))
    blocked = gateway_lifecycle_block(
        command=command, env=env, env_type="local", cwd=env.cwd, workdir=None,
        session_key="wb1837-hint-test",
    )
    return None if blocked is None else json.loads(blocked)["error"]


@pytest.mark.parametrize("command", [
    'cd "$PROJECT" && ./run.sh',
    " || ".join(f"cd /nowhere/n{i}" for i in range(40)) + "; ./run.sh",
], ids=["unknown-directory", "too-many-directories"])
def test_unlocated_script_refusal_says_how_to_call_it(tree, command):
    error = _error(command, tree / "cwd")

    assert error is not None and "./run.sh" in error
    assert _HINT in error


def test_the_advice_works_and_still_scans_the_script(tree):
    clean = _script(tree / "project" / "run.sh", "echo fine")
    assert _error(shlex.quote(str(clean)), tree / "cwd") is None

    _script(clean, "hermes gateway restart")
    error = _error(shlex.quote(str(clean)), tree / "cwd")
    assert error is not None and "restart, stop, or uninstall the gateway" in error


def test_cron_job_refusal_carries_the_same_advice(tree):
    script = _script(tree / "cwd" / "job.sh", 'cd "$PROJECT" && ./run.sh')

    with pytest.raises(GatewayLifecycleBlocked) as refused:
        check_gateway_lifecycle("nightly job", str(script))
    assert _HINT in str(refused.value)


def test_other_refusals_do_not_get_advice_that_would_not_help(tree):
    oversized = tree / "project" / "big.sh"
    oversized.write_text("#" * (1024 * 1024 + 1) + "\n", encoding="utf-8")

    error = _error(shlex.quote(str(oversized)), tree / "cwd")
    assert error is not None and "larger than the scan cap" in error
    assert _HINT not in error
