"""WB-1837: a refusal about a leftover of the command line says so, and lifts nothing.

``shlex`` knows no shell grammar, so the guard reads ``)/..`` (out of nested quotes) or ``>/dev/null``
(behind ``$(…)``) as an executed script it cannot find, and refuses. That stays: telling a harmless
leftover from a script start takes a second shell parser inside a protection boundary, and on 4,526 real
scripts it lifted none. What changed is the wording and which word a refusal names. The verdicts are
pinned here: the 29 logged refusals and every counterexample are refused, as they were before.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from cron import lifecycle_guard
from tools.terminal_tool_guards import gateway_lifecycle_block

_REPO = Path(__file__).resolve().parents[2]
_LIFECYCLE = "restart, stop, or uninstall the gateway"
_UNKNOWN_DIR = "directory the guard cannot determine"
_LEFTOVER = "ls $(pwd) >/dev/null"  # read as a script called `>/dev/null`

# The 29 refusals of 2026-12-11..22 that named no script, by shape:
# id -> (how often, word the log named, text, the same work written so that it can be scanned).
_LOGGED_REFUSALS = {
    "own-directory": (
        16, ")/..", 'BASE=$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)\necho "$BASE"',
        'SELF=$(readlink -f "${BASH_SOURCE[0]}")\nBASE=$(cd "$(dirname "$SELF")/.." && pwd)\necho "$BASE"'),
    "sibling-of-own-directory": (
        1, ")/../units/systemd",
        'cd "$ROOT"\nUNITS=$(readlink -f "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../units/systemd")',
        'SELF=$(readlink -f "${BASH_SOURCE[0]}")\nUNITS=$(readlink -f "$(dirname "$SELF")/../units/systemd")\ncd "$ROOT"'),
    "redirect-behind-substitution": (
        9, ">/dev/null", 'cd "$ROOT"\nwc -l -- $(ls src) >/dev/null 2>&1 || true',
        'cd "$ROOT"\nwc -l >/dev/null 2>&1 -- $(ls src) || true'),
    "log-of-a-subshell": (
        1, ">$OUT/train.log", '( cd "$ROOT" && ls runs ) >"$OUT/train.log" 2>&1 || true',
        'cd "$ROOT"\nls runs >"$OUT/train.log" 2>&1 || true'),
    "checksums-of-a-subshell": (
        1, ">$OUT/sums.sha256", '( cd "$OUT" && find . -type f | sort | xargs sha256sum ) >"$OUT/sums.sha256"',
        'cd "$OUT"\nfind . -type f | sort | xargs sha256sum >"$OUT/sums.sha256"'),
    # No leftover but code nobody scanned: there is no harmless way to write it.
    "code-from-a-file": (1, "<", 'cd "$WORK"\nbash < "$TOOLS/deploy.sh"', None),
}

# The same leftovers in other surroundings: id -> (leftover, text, rewritten).
_MORE_LEFTOVERS = {
    "lock-file": (
        "9>>$HOME/.cache/demo.lock", 'cd "$ROOT"\nexec 9>>"$HOME/.cache/demo.lock"\nls',
        'exec 9>>"$HOME/.cache/demo.lock"\ncd "$ROOT"\nls'),
    "another-program": (
        ">/dev/null", 'cd "$ROOT"\nmake $(ls) >/dev/null', 'cd "$ROOT"\nfiles=$(ls)\nmake $files >/dev/null'),
    "another-program-in-own-directory": (
        ")/..", 'BASE=$(cd "$(dirname "$(readlink -f "$0")")/.." && make)',
        'SELF=$(readlink -f "$0")\nBASE=$(cd "$(dirname "$SELF")/.." && make)'),
}
_LEFTOVERS = {
    **{shape: case[1:] for shape, case in _LOGGED_REFUSALS.items() if case[3] is not None}, **_MORE_LEFTOVERS}

# Each text starts a script in $WORK, a directory the guard cannot know. `restart.sh`, `shadow/ls`, `python`,
# `cd`, `.venv/bin/python`, `>/dev/null` and `)/run` in it are scripts.
_STARTS_A_SCRIPT = {
    "redirect-first": ">/dev/null ./restart.sh",
    "redirects-before-shell": ">/dev/null 2>&1 bash restart.sh",
    "redirect-and-continuation": ">/dev/null \\\n./restart.sh",
    "exec-with-lock": 'exec 9>"$WORK/lock" ./restart.sh',
    "in-substitution": "ls $(./restart.sh) >/dev/null",
    "in-quoted-substitution": 'echo "$(bash "./restart.sh")"',
    "in-nested-quotes": '"$(dirname "$(readlink -f "restart.sh")")/restart.sh"',
    "in-subshell": '( ls; ./restart.sh ) >"$WORK/log"',
    "in-backticks": "echo `./restart.sh`",
    "in-process-substitution": "cat <(./restart.sh)",
    "in-default-value": "echo ${unset:-$(./restart.sh)}",
    "in-array-index": "a[$(./restart.sh)0]=1",
    "in-arithmetic": "echo $(( $(./restart.sh) + 1 ))",
    "behind-hash-in-word": "echo a#b; ./restart.sh",
    "behind-parameter-length": "echo ${#WORK}; ./restart.sh",
    "behind-quote-in-comment": "ls # $(ls \"\n./restart.sh \"\n)\"",
    "behind-continued-comment": "ls # \\\n./restart.sh",
    "in-background": "./restart.sh & wait",
    "then-branch": "if true; then ./restart.sh; fi",
    "group": "{ ./restart.sh; }",
    "negated": "! ./restart.sh",
    "case-arm": "case x in x) ./restart.sh;; esac",
    "loop-variable": 'for s in ./restart.sh; do "$s"; done',
    "variable": 's=./restart.sh; "$s"',
    "positional": 'set -- ./restart.sh; "$@"',
    "function": "go() { ./restart.sh; }; go",
    "function-with-harmless-name": "ls() { ./restart.sh; }; ls",
    "eval": "eval './restart.sh'",
    "trap": "trap './restart.sh' EXIT",
    "shell-c": "bash -c './restart.sh'",
    "file-to-shell": "bash < restart.sh",
    "pipe-to-shell": "cat restart.sh | sh",
    "source-process": "source <(cat restart.sh)",
    "heredoc-to-shell": "bash <<'EOF'\n./restart.sh\nEOF",
    "wrapper": "timeout 5 ./restart.sh",
    "xargs": "echo ./restart.sh | xargs -n 1 env",
    "xargs-replace": "echo ./restart.sh | xargs -I % env %",
    "find-exec": "find . -name restart.sh -exec {} \\;",
    "find-exec-literal": "find . -name restart.sh -exec ./restart.sh \\;",
    "program-with-own-exec": "awk 'BEGIN { system(\"./restart.sh\") }'",
    "changed-path": 'PATH="$WORK/shadow:$PATH"; ls',
    "path-for-one-command": 'PATH="$WORK/shadow:$PATH" ls',
    "path-through-printf": 'printf -v PATH %s "$WORK/shadow:$PATH"; ls',
    "script-called-cd": "./cd x",
    "script-called-python": "./python x",
    "script-in-place-of-venv-python": ".venv/bin/python x",
    "quoted-redirect-lookalike": "'>/dev/null'",
    "escaped-redirect-lookalike": "\\>/dev/null",
    "quoted-leftover-lookalike": "')/run'",
}


class _FakeEnv:
    def __init__(self, cwd: str) -> None:
        self.cwd = cwd

    def execute(self, command: str, **_kwargs):
        return {"returncode": 1, "output": ""}


@pytest.fixture(autouse=True)
def _supervised(monkeypatch):
    from tools import process_registry

    monkeypatch.setattr(process_registry, "_is_supervised_gateway_process", lambda: True)


def _script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture
def session(tmp_path):
    """The session's directory. It holds none of the scripts the texts mention."""
    (tmp_path / "session").mkdir()
    return tmp_path / "session"


@pytest.fixture
def work(session):
    """$WORK of the counterexamples. Every script in it only leaves a mark."""
    folder = session.parent / "work"
    for name in ("restart.sh", "shadow/ls", "python", "cd", ".venv/bin/python", ">/dev/null", ")/run"):
        _script(folder / name, f"touch {shlex.quote(str(session.parent / 'mark'))}")
    return folder


def _ran(argv: list[str], work: Path) -> bool:
    """Whether bash, started outside $WORK, ends up running one of the marker scripts."""
    subprocess.run(
        ["bash", *argv], cwd=work.parent / "session", timeout=20, check=False, stdin=subprocess.DEVNULL,
        capture_output=True, env={"PATH": "/usr/bin:/bin", "WORK": str(work)},
    )
    return (work.parent / "mark").exists()


def _error(command: str, cwd: Path) -> str | None:
    env = _FakeEnv(str(cwd))
    blocked = gateway_lifecycle_block(
        command=command, env=env, env_type="local", cwd=env.cwd, workdir=None,
        session_key="wb1837-leftover-test",
    )
    return None if blocked is None else json.loads(blocked)["error"]


def _refusal(command: str, cwd: Path) -> str:
    error = _error(command, cwd)
    assert error is not None, "expected the guard to refuse"
    return error


# --- the verdicts: nothing that was refused is lifted ------------------------------------------

def test_the_log_is_covered_completely():
    assert sum(case[0] for case in _LOGGED_REFUSALS.values()) == 29


@pytest.mark.parametrize("shape", _LOGGED_REFUSALS)
def test_logged_refusal_stands_typed_and_inside_a_called_script(session, shape):
    _count, word, text, _rewritten = _LOGGED_REFUSALS[shape]
    assert f"`{word}`" in _refusal(text, session)
    script = _script(session.parent / "tools" / "report", f"set -euo pipefail  # strict\n{text}\nexit 0")
    assert f"`{word}`" in _refusal(f"bash {shlex.quote(str(script))}", session)


@pytest.mark.parametrize("position", ["before", "after"])
@pytest.mark.parametrize("shape", _STARTS_A_SCRIPT)
def test_script_start_beside_a_leftover_is_refused(session, shape, position):
    lines = [_LEFTOVER, _STARTS_A_SCRIPT[shape]]
    text = "\n".join(['cd "$WORK"', *(lines if position == "after" else reversed(lines))])
    assert _error(text, session) is not None
    script = _script(session.parent / "tools" / "report", text)
    assert _error(str(script), session) is not None


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("shape", _STARTS_A_SCRIPT)
def test_counterexample_really_starts_a_script(work, shape):
    """Otherwise the test above would prove nothing."""
    assert _ran(["-c", f'cd "$WORK"\n{_STARTS_A_SCRIPT[shape]}'], work)


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("command", ['cat code >>"$0"', 'S=$0; echo ./restart.sh >>"$S"'])
def test_script_that_extends_itself_is_refused(session, work, command):
    """bash reads a script while it runs it, so what the text writes may run as well."""
    (work / "code").write_text("./restart.sh\n", encoding="utf-8")
    script = _script(session.parent / "tools" / "report", f'cd "$WORK"\n{_LEFTOVER}\n{command}')
    assert _error(str(script), session) is not None
    assert _ran([str(script)], work)


# REPORT only reads, but its caller changes what it does. INNER is read by a second shell, after the first
# one has put its variables into the text.
_CHANGED_BY_THE_CALLER = {
    "path": 'PATH="$WORK/shadow:$PATH" bash REPORT',
    "exported-path": 'export PATH="$WORK/shadow:$PATH"; REPORT',
    "path-through-env": 'env PATH="$WORK/shadow:$PATH" bash REPORT',
    "path-through-env-by-path": '/usr/bin/env PATH="$WORK/shadow:$PATH" bash REPORT',
    "exported-function": "ls() { \"$WORK/restart.sh\"; }; export -f ls; bash REPORT",
    "startup-file": 'BASH_ENV="$WORK/restart.sh" bash REPORT',
    "trace-prompt": "PS4='$(\"$WORK/restart.sh\")' bash -x REPORT",
    "another-script-before": 'bash "$WORK/restart.sh"; bash REPORT',
    "inner-text": 'X="; ./restart.sh"; bash -c "INNER $X"',
    "inner-text-from-a-file": 'X=$(cat "$WORK/payload"); bash -c "INNER $X"',
    "inner-text-from-arguments": 'set -- "; ./restart.sh"; bash -c "INNER $1"',
    "inner-text-behind-a-wrapper": 'X="; ./restart.sh"; timeout 5 bash -c "INNER $X"',
}


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("shape", _CHANGED_BY_THE_CALLER)
def test_reading_text_that_its_caller_changes_is_refused(session, work, shape):
    (work / "payload").write_text("; ./restart.sh", encoding="utf-8")
    report = _script(session.parent / "tools" / "report", f'cd "$WORK"\n{_LEFTOVER}')
    text = _CHANGED_BY_THE_CALLER[shape].replace("REPORT", str(report)).replace("INNER", f"cd $WORK; {_LEFTOVER}")
    assert _error(text, session) is not None
    assert _ran(["-c", text], work)


@pytest.mark.parametrize("call", ["", "bash", "bash -x", "bash -i", "env", "nohup", "source", "."])
def test_no_call_of_a_reading_script_is_lifted(session, call):
    report = _script(session.parent / "tools" / "report", f'cd "$WORK"\n{_LEFTOVER}\nbash {session.parent}/tools/helper')
    for helper in ("wc -l", "touch x", 'PATH="$1"', "make"):
        _script(session.parent / "tools" / "helper", helper)
        assert "`>/dev/null`" in _refusal(f"{call} {report} x".strip(), session)


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("folder", ["/dev/fd", "/proc/self/fd", "//dev/fd", "/usr/../dev/fd"])
def test_path_that_is_another_file_in_another_process_is_refused(session, folder):
    report = _script(session.parent / "tools" / "report", f'cd "$WORK"\n{_LEFTOVER}')
    with report.open(encoding="utf-8") as handle:
        assert _error(f"bash {folder}/{handle.fileno()}", session) is not None


def test_a_leftover_is_refused_on_another_machine_too(session):
    report = _script(session.parent / "tools" / "report", f'cd "$WORK"\n{_LEFTOVER}')
    for command in (f"bash {report}", f'cd "$WORK"\n{_LEFTOVER}'):
        unsafe, _reason = lifecycle_guard.scan_gateway_lifecycle(
            command, cwd=str(session), read_remote_script=lambda _path: None)
        assert unsafe is True


@pytest.mark.parametrize("command", [
    "ls", "wc -l runs", "exit 0", "set -eu", "MY_PATH=x",  # only read, and are refused like the rest
    "make", "python3 -m demo", "npm test", "unknown-program", "kill 1", "git ls-files",  # core.fsmonitor hook
    "sort --compress-program=./restart.sh runs", "find . -delete", "xargs ls", "command ls", "exec ls", "env ls",
    "exec <restart.sh",  # a shell that reads its commands from stdin goes on with the script
    "alias ls=./restart.sh", "hash -p ./restart.sh ls", "set -k", "set -x", 'set "$OPTIONS"', "export A=1",
    'uniq code "$0"', 'sort -o "$0" code', 'tee "$0"', "touch x",  # write files
    # A shell evaluates some text as an expression, and `a[$(./restart.sh)]` in it runs the script.
    "D='$'; X=\"a[$D(./restart.sh)]\"", "X=$(cat payload); ls {a[X]}>/dev/null", "echo $a[X]",
    '[ -v "$(cat payload)" ]', 'test -v "$(cat payload)"', "test -v a", 'exit "$(cat payload)"', "exit X",
    "echo ${a[X]}", "echo ${HOME:X}", "echo ${!X}", "echo ${!X*}", "echo ${PS4:=x}",
    "RANDOM=$(cat payload)", "SECONDS=$(cat payload)", "OPTIND+=$(cat payload)",
    # Variables that change what a plain name runs, are run themselves, or change how text is read.
    *(f"{name}=x" for name in (
        "PATH", "path", "EXECIGNORE", "BASH_ENV", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "NULLCMD", "PS4",
        "PROMPT_COMMAND", "COLUMNS", "LC_ALL", "LANG", "POSIXLY_CORRECT")),
])
def test_nothing_beside_a_leftover_lifts_its_refusal(session, command):
    assert _error(f'cd "$WORK"\n{_LEFTOVER}\n{command}', session) is not None


# --- programs ----------------------------------------------------------------------------------

def test_program_in_an_unknown_directory_is_refused(session):
    """`.venv/bin/python` looks like a program, but only its content could tell."""
    assert "`.venv/bin/python`" in _refusal('cd "$PROJECT" && .venv/bin/python -m demo', session)


@pytest.mark.platforms("posix")
def test_program_by_absolute_path_is_judged_by_its_content(session):
    venv = session.parent / "project" / ".venv" / "bin"
    venv.mkdir(parents=True)
    os.symlink(Path(sys.executable).resolve(), venv / "python")
    assert _error(f'cd "$PROJECT" && {shlex.quote(str(venv / "python"))} -m demo', session) is None

    (venv / "python").unlink()
    _script(venv / "python", "hermes gateway restart")
    assert _LIFECYCLE in _refusal(f'cd "$PROJECT" && {shlex.quote(str(venv / "python"))} -m demo', session)


# --- the refusal names what matters, and its advice works --------------------------------------

@pytest.mark.parametrize("shape", _LEFTOVERS)
def test_refusal_for_a_leftover_says_what_to_do(session, shape):
    leftover, text, rewritten = _LEFTOVERS[shape]
    error = _refusal(text, session)
    assert f"`{leftover}`" in error and "Split it into simpler commands, or move it in front of the `cd`" in error
    assert _UNKNOWN_DIR not in error and "absolute path" not in error
    assert _error(rewritten, session) is None


def test_the_test_runner_can_be_called_from_inside_the_gateway(session):
    """9 of the 29 refusals hit scripts/run_tests.sh, the only allowed way to run tests."""
    runner = shlex.quote(str(_REPO / "scripts" / "run_tests.sh"))
    assert _error(f"{runner} tests/tools/test_lifecycle_guard_remnants.py", session) is None


def test_refusal_names_the_script_instead_of_the_leftover(session):
    error = _refusal(f'cd "$WORK"\n{_LEFTOVER}\nbash "$TOOLS/deploy.sh"', session)
    assert "`$TOOLS/deploy.sh`" in error and "`>/dev/null`" not in error


def test_a_restart_in_a_known_script_is_named_before_any_leftover(session):
    helper = _script(session.parent / "tools" / "helper", "hermes gateway restart")
    assert _LIFECYCLE in _refusal(f'cd "$WORK"\n{_LEFTOVER}\n{shlex.quote(str(helper))}', session)


@pytest.mark.parametrize("nested", [False, True], ids=["typed", "in-a-script"])
def test_a_crash_behind_a_leftover_does_not_lift_its_refusal(session, monkeypatch, nested):
    """Leftovers are looked at last. The walk used to refuse at the leftover, before it read the script
    whose scan now crashes; a crash otherwise counts as "the walk found nothing"."""
    helper = _script(session.parent / "tools" / "helper", "ls")
    text = f'cd "$WORK"\n{_LEFTOVER}\n{shlex.quote(str(helper))}'
    if nested:
        text = shlex.quote(str(_script(session.parent / "tools" / "report", text)))
    real = lifecycle_guard._read_referenced_script

    def crash(path, **kwargs):
        if path.name == "helper":
            raise RuntimeError("scanner bug")
        return real(path, **kwargs)
    monkeypatch.setattr(lifecycle_guard, "_read_referenced_script", crash)
    assert "`>/dev/null`" in _refusal(text, session)


def test_code_fed_to_a_shell_is_not_taken_for_a_leftover(session):
    """The 29th refusal of the log: `<` stands for a script nobody scanned."""
    for command in ('bash < "$TOOLS/deploy.sh"', 'source <(cat "$TOOLS/deploy.sh")', 'bash <"$TOOLS/deploy.sh"'):
        assert _UNKNOWN_DIR in _refusal(f'cd "$WORK"\n{command}', session)
