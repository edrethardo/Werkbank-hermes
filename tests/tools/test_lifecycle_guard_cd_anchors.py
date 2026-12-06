"""WB-1742 security review: directory changes before an executed relative script.

The guard resolves an executed ``./script`` against every directory the shell may be in at that
point ("anchors"): the session cwd plus each ``cd``/``pushd`` target (relative targets resolved
against all earlier anchors). Only the bare builtin token counts as a directory change — a
``./cd`` or ``/x/pushd`` is an executable and is scanned like any other. When a ``cd`` target
cannot be determined (``cd $VAR``, ``cd -``, ``cd ~user`` ...), an executed relative script that
exists in none of the known anchors fails closed; too many anchors fail closed as well.
"""

from __future__ import annotations

import json
import shlex
from pathlib import Path

import pytest

from tools.terminal_tool_guards import gateway_lifecycle_block

_EVIL = "#!/usr/bin/env bash\nhermes gateway restart\n"
_CLEAN = "#!/usr/bin/env bash\necho fine\n"
_LIFECYCLE = "restart, stop, or uninstall the gateway"
_UNKNOWN_DIR = "directory the guard cannot determine"
_TOO_MANY = "too many possible working directories"
_WERKBANK = Path("/data/projects/agent_ticket")


class _FakeEnv:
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


def _script(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def tree(tmp_path):
    """``cwd`` (session cwd, holds ``ok``/``cd``/``pushd`` look-alikes), ``a``/``b``/``x`` targets."""
    root = tmp_path
    for name in ("cwd", "a", "b", "x", "evil"):
        (root / name).mkdir()
    _script(root / "cwd" / "ok", _CLEAN)
    _script(root / "cwd" / "cd", _EVIL)
    _script(root / "cwd" / "pushd", _EVIL)
    _script(root / "evil" / "pushd", _EVIL)
    _script(root / "x" / "s", _EVIL)
    _script(root / "a" / "s", _EVIL)
    _script(root / "a" / "sub" / "s", _EVIL)
    _script(root / "b" / "clean", _CLEAN)
    return root


def _block(command: str, cwd: Path, workdir=None, env_type="local"):
    env = _FakeEnv(str(cwd))
    return gateway_lifecycle_block(
        command=command, env=env, env_type=env_type, cwd=env.cwd, workdir=workdir,
        session_key="wb1742-cd-anchor-test",
    )


def _error(result) -> str:
    assert result is not None, "expected the guard to block"
    return json.loads(result)["error"]


def _q(path: Path) -> str:
    return shlex.quote(str(path))


# (HOCH) basename look-alikes must be scanned, not treated as the builtin.
@pytest.mark.parametrize("build", [
    lambda t: f"./cd {_q(t / 'x')}",
    lambda t: f"./pushd {_q(t / 'x')}",
    lambda t: f"{_q(t / 'evil' / 'pushd')} y",
    lambda t: f"env FOO=1 ./cd {_q(t / 'x')}",
], ids=["./cd", "./pushd", "abs-pushd", "env-./cd"])
def test_cd_lookalike_executable_is_scanned(tree, build):
    assert _LIFECYCLE in _error(_block(build(tree), tree / "cwd"))


# (MITTEL) every reachable directory is an anchor.
@pytest.mark.parametrize("build", [
    lambda t: f"pushd {_q(t / 'x')} && ./s",
    lambda t: f"cd {_q(t / 'x')}; ./s",
    lambda t: f"cd {_q(t / 'a')} || cd {_q(t / 'b')}; ./s",
    lambda t: f"cd {_q(t / 'a')} || cd {_q(t / 'b')}; cd sub; ./s",
    lambda t: f"(cd {_q(t / 'x')}; ./s)",
    lambda t: f"cd {_q(t / 'a')} && cd sub && ./s",
    lambda t: f"cd {_q(t)} && cd x && ./s",
    lambda t: "sh -c " + shlex.quote(f"cd {_q(t / 'x')} && ./s"),
    lambda t: f"cd {_q(t / 'b')} | ./cd",
    lambda t: f"cd -P -- {_q(t / 'x')} && ./s",
    lambda t: f"cd {_q(t / 'x')} && bash s",
], ids=["pushd", "semicolon", "or-chain", "or-chain-relative", "subshell", "cd-A-cd-B",
        "cd-relative", "sh-c", "pipe-after-cd", "cd-options", "bash-arg"])
def test_every_cd_anchor_is_scanned(tree, build):
    assert _LIFECYCLE in _error(_block(build(tree), tree / "cwd"))


def test_anchor_overflow_fails_closed(tree):
    hops = " || ".join(f"cd {_q(tree / f'n{i}')}" for i in range(40))
    assert _TOO_MANY in _error(_block(f"{hops}; ./ok", tree / "cwd"))


# (MITTEL) unknown cd target + relative script found in no anchor -> fail closed.
@pytest.mark.parametrize("prefix", [
    "cd -", "cd $VAR", 'cd "$VAR"', "cd ~nosuchuser-wb1742", "cd $(mktemp -d)",
    "cd `pwd`/x", "cd x*", "pushd", "popd", "pushd +1",
], ids=["cd-dash", "cd-var", "cd-var-quoted", "cd-tilde-user", "cd-subst",
        "cd-backtick", "cd-glob", "pushd-bare", "popd", "pushd-plus"])
def test_unknown_cd_target_then_missing_relative_script_fails_closed(tree, prefix, monkeypatch):
    monkeypatch.setenv("HOME", str(tree / "b"))  # never let a real home hold an `s`
    assert _UNKNOWN_DIR in _error(_block(f"{prefix} && ./s", tree / "cwd"))


@pytest.mark.parametrize("command", [
    "cd $VAR && echo ./s",            # mention, not executed
    "cd $VAR && ./ok",                # exists (clean) in the session cwd anchor
    "cd $VAR && /bin/true",           # absolute
    "cd $VAR && ls -la",              # no path in command position
    "cat <<'EOF'\ncd $VAR && ./s\nEOF",  # inert heredoc body
], ids=["mention", "exists-in-cwd", "absolute", "plain", "heredoc"])
def test_unknown_cd_target_allows_what_it_can_resolve(tree, command):
    assert _block(command, tree / "cwd") is None


def test_bare_cd_uses_home_as_anchor(tree, monkeypatch):
    monkeypatch.setenv("HOME", str(tree / "x"))
    assert _LIFECYCLE in _error(_block("cd && ./s", tree / "cwd"))
    assert _LIFECYCLE in _error(_block("cd ~ && ./s", tree / "cwd"))
    monkeypatch.setenv("HOME", str(tree / "b"))
    assert _block("cd && ./clean", tree / "cwd") is None  # HOME is known: no fail-closed


def test_cd_dash_after_known_cd_returns_to_known_anchor(tree):
    assert _block(f"cd {_q(tree / 'b')} && cd - && ./ok && ./clean", tree / "cwd") is None


def test_clean_scripts_after_cd_stay_allowed(tree):
    assert _block(f"cd {_q(tree / 'b')} && ./clean", tree / "cwd") is None
    assert _block(f"cd {_q(tree / 'a')} || cd {_q(tree / 'b')}; ./clean", tree / "cwd") is None


@pytest.mark.skipif(not (_WERKBANK / "bin" / "wb").is_file(), reason="real Werkbank checkout absent")
def test_real_werkbank_cli_stays_allowed(tmp_path):
    """Read-only: the guard only reads bin/wb; nothing is executed."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    command = (
        f"cd {_WERKBANK} && env HERMES_SESSION_ID=wb1742-test bin/wb result WB-1742 "
        "--file /nonexistent/bericht.md --status review"
    )
    assert _block(command, elsewhere) is None
    assert _block("bin/wb --help", elsewhere, workdir=str(_WERKBANK)) is None
    assert _block(f"cd {_WERKBANK} && ./bin/wb list", elsewhere) is None
