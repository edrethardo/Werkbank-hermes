"""WB-1837: a refusal must be about a script, not about leftovers of the command line.

``shlex`` knows no shell grammar, so the guard used to read ``)/..`` (out of nested quotes) or
``>/dev/null`` (behind ``$(…)``) as an executed script it cannot find, and refused. Such a refusal is
lifted only when a strict reader understands the whole command with every script it calls, and all of
it only reads. Everything else stays refused: the counterexamples below really start a script (each one
is run in bash with a harmless marker) and must never be lifted.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from cron.lifecycle_guard import scan_gateway_lifecycle
from tools.terminal_tool_guards import gateway_lifecycle_block

_REPO = Path(__file__).resolve().parents[2]
_LIFECYCLE = "restart, stop, or uninstall the gateway"
_UNKNOWN_DIR = "directory the guard cannot determine"
_LEFTOVER = "ls $(pwd) >/dev/null"  # read as a script called `>/dev/null`

# The 29 refusals of 2026-12-11..22 that named no script: 16 x `)/..`, 1 x `)/../…`, 9 x `>/dev/null`,
# 2 x `>…/file` and 1 x `<`. By shape: id -> (leftover the log named, text).
_FALSE_ALARMS = {
    "own-directory": (
        ")/..", 'BASE=$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)\necho "$BASE"'),
    "sibling-of-own-directory": (
        ")/../units/systemd",
        'cd "$ROOT"\nUNITS=$(readlink -f "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../units/systemd")'),
    "redirect-behind-substitution": (
        ">/dev/null", 'cd "$ROOT"\nwc -l -- $(ls src) >/dev/null 2>&1 || true'),
    "argument-behind-substitution": (
        "$OUT/counts.tsv", 'cd "$ROOT"\ncmp $(ls -t runs | head -1) "$OUT/counts.tsv"'),
}

# Leftovers that stay refused: id -> (leftover, text, the same work written as the refusal advises).
# The first two are the `>…/file` refusals: a text that writes a file the guard does not know may
# extend the running script. `<` is no leftover but code nobody scanned, see the last test.
_KEPT = {
    "log-of-a-subshell": (
        ">$OUT/train.log", '( cd "$ROOT" && ls runs ) >"$OUT/train.log" 2>&1 || true',
        'cd "$ROOT"\nls runs >"$OUT/train.log" 2>&1 || true'),
    "checksums-of-a-subshell": (
        ">$OUT/sums.sha256", '( cd "$OUT" && find . -type f | sort | xargs sha256sum ) >"$OUT/sums.sha256"',
        'cd "$OUT"\nfind . -type f | sort | xargs sha256sum >"$OUT/sums.sha256"'),
    "lock-file": (
        "9>>$HOME/.cache/demo.lock", 'cd "$ROOT"\nexec 9>>"$HOME/.cache/demo.lock"\nls',
        'exec 9>>"$HOME/.cache/demo.lock"\ncd "$ROOT"\nls'),
    "another-program": (
        ">/dev/null", 'cd "$ROOT"\nmake $(ls) >/dev/null', 'cd "$ROOT"\nfiles=$(ls)\nmake $files >/dev/null'),
    "another-program-in-own-directory": (
        ")/..", 'BASE=$(cd "$(dirname "$(readlink -f "$0")")/.." && make)',
        'SELF=$(readlink -f "$0")\nBASE=$(cd "$(dirname "$SELF")/.." && make)'),
}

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


# --- the false alarms are gone -----------------------------------------------------------------

@pytest.mark.parametrize("shape", _FALSE_ALARMS)
def test_leftover_is_not_a_script_when_typed(session, shape):
    assert _error(_FALSE_ALARMS[shape][1], session) is None


@pytest.mark.parametrize("shape", _FALSE_ALARMS)
def test_leftover_is_not_a_script_inside_a_called_script(session, shape):
    script = _script(session.parent / "tools" / "report", f"set -euo pipefail  # strict\n{_FALSE_ALARMS[shape][1]}\nexit 0")
    assert _error(f"bash {shlex.quote(str(script))}", session) is None


@pytest.mark.parametrize("give_up", ["unclear", "crash"])
@pytest.mark.parametrize("shape", _FALSE_ALARMS)
def test_without_the_strict_reading_the_refusal_stands(session, monkeypatch, shape, give_up):
    """Fail closed, and proof that each shape reproduces the leftover the log named."""
    def reader(_text):
        if give_up == "crash":
            raise RuntimeError("reader bug")

    monkeypatch.setattr("tools.shell_commands.read_shell_commands", reader)
    leftover, text = _FALSE_ALARMS[shape]
    assert f"`{leftover}`" in _refusal(text, session)


def test_the_test_runner_can_be_called_from_inside_the_gateway(session):
    """9 of the 29 refusals hit scripts/run_tests.sh, the only allowed way to run tests."""
    runner = shlex.quote(str(_REPO / "scripts" / "run_tests.sh"))
    assert _error(f"{runner} tests/tools/test_lifecycle_guard_remnants.py", session) is None


# --- whatever starts a script stays refused ----------------------------------------------------

@pytest.mark.parametrize("position", ["before", "after"])
@pytest.mark.parametrize("shape", _STARTS_A_SCRIPT)
def test_script_start_beside_a_leftover_stays_refused(session, shape, position):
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
def test_script_that_extends_itself_stays_refused(session, work, command):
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
def test_reading_text_that_its_caller_changes_stays_refused(session, work, shape):
    (work / "payload").write_text("; ./restart.sh", encoding="utf-8")
    report = _script(session.parent / "tools" / "report", f'cd "$WORK"\n{_LEFTOVER}')
    assert _error(f"bash {report}", session) is None and _error(str(report), session) is None
    text = _CHANGED_BY_THE_CALLER[shape].replace("REPORT", str(report)).replace("INNER", f"cd $WORK; {_LEFTOVER}")
    assert _error(text, session) is not None
    assert _ran(["-c", text], work)


def test_script_that_calls_a_reading_script_is_judged_with_it(session):
    tools = session.parent / "tools"
    report = _script(tools / "report", f'cd "$WORK"\n{_LEFTOVER}\nbash {tools / "helper"} "$1"\n{tools / "report"}')
    _script(tools / "helper", "wc -l $(ls)")
    assert _error(f"{report} x", session) is None
    for helper in ("touch x", 'PATH="$1"', "make"):
        _script(tools / "helper", helper)
        assert "`>/dev/null`" in _refusal(f"{report} x", session)


@pytest.mark.parametrize("call", ["bash -x", "bash -i", "env", "nohup", "source", "."])
def test_only_a_plain_call_of_a_reading_script_is_lifted(session, call):
    report = _script(session.parent / "tools" / "report", f'cd "$WORK"\n{_LEFTOVER}')
    assert _error(f"{call} {report}", session) is not None


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("folder", ["/dev/fd", "/proc/self/fd", "//dev/fd", "/usr/../dev/fd"])
def test_path_that_is_another_file_in_another_process_stays_refused(session, folder):
    report = _script(session.parent / "tools" / "report", f'cd "$WORK"\n{_LEFTOVER}')
    with report.open(encoding="utf-8") as handle:
        assert _error(f"bash {folder}/{handle.fileno()}", session) is not None


def test_scripts_on_another_machine_are_not_judged_by_a_local_file(session):
    report = _script(session.parent / "tools" / "report", f'cd "$WORK"\n{_LEFTOVER}')
    for command, refused in ((f"bash {report}", True), (f'cd "$WORK"\n{_LEFTOVER}', False)):
        unsafe, _reason = scan_gateway_lifecycle(command, cwd=str(session), read_remote_script=lambda _path: None)
        assert unsafe is refused


def test_harmless_looking_script_with_a_gateway_restart_stays_blocked(session):
    report = _script(session.parent / "tools" / "nightly-report",
                     f'cd "$DATA"\n{_LEFTOVER}\nwc -l $(ls) >/dev/null\nhermes gateway restart')
    command = f"cd {shlex.quote(str(session))} && {shlex.quote(str(report))} --format text"
    assert _LIFECYCLE in _refusal(command, session)


@pytest.mark.parametrize("command", [
    "make", "python3 -m demo", "npm test", "unknown-program", "kill 1", "git ls-files",  # core.fsmonitor hook
    "sort --compress-program=./restart.sh runs", "find . -delete", "xargs ls", "command ls", "exec ls", "env ls",
    "exec <restart.sh",  # a shell that reads its commands from stdin goes on with the script
    "alias ls=./restart.sh", "hash -p ./restart.sh ls", "set -k", "set -x", 'set "$OPTIONS"', "export A=1",
    'uniq code "$0"', 'sort -o "$0" code', 'tee "$0"', "touch x",  # write files
])
def test_command_that_may_do_more_than_read_keeps_the_refusal(session, command):
    assert _error(f'cd "$WORK"\n{_LEFTOVER}\n{command}', session) is not None


# A shell evaluates some text as an expression, and `a[$(./restart.sh)]` in it runs the script. The text
# may come from a file or be put together from harmless pieces.
@pytest.mark.parametrize("command", [
    "D='$'; X=\"a[$D(./restart.sh)]\"", "X=$(cat payload); ls {a[X]}>/dev/null", "echo $a[X]",
    '[ -v "$(cat payload)" ]', 'test -v "$(cat payload)"', "test -v a", 'exit "$(cat payload)"', "exit X",
    "echo ${a[X]}", "echo ${HOME:X}", "echo ${!X}", "echo ${!X*}", "echo ${PS4:=x}",
    "RANDOM=$(cat payload)", "SECONDS=$(cat payload)", "OPTIND+=$(cat payload)",
])
def test_text_that_a_shell_evaluates_keeps_the_refusal(session, command):
    assert _error(f'cd "$WORK"\n{_LEFTOVER}\n{command}', session) is not None


@pytest.mark.parametrize("name", [
    "PATH", "path", "EXECIGNORE", "BASH_ENV", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES",  # what a plain name runs
    "NULLCMD", "PS4", "PROMPT_COMMAND", "COLUMNS",  # run or evaluated by a shell
    "LC_ALL", "LANG", "POSIXLY_CORRECT",  # how a shell reads the text behind it
])
def test_variable_that_changes_the_shell_keeps_the_refusal(session, name):
    assert _error(f'cd "$WORK"\n{_LEFTOVER}\n{name}=x', session) is not None
    assert _error(f'cd "$WORK"\n{_LEFTOVER}\nMY_{name}=x', session) is None


@pytest.mark.platforms("linux")
def test_every_variable_bash_knows_keeps_the_refusal(session):
    names = subprocess.run(["bash", "--norc", "-c", "compgen -v"], env={"PATH": "/usr/bin:/bin"},
                           capture_output=True, text=True, check=True, timeout=20).stdout.split()
    assert "RANDOM" in names
    assert [name for name in names if _error(f'cd "$WORK"\n{_LEFTOVER}\n{name}=x', session) is None] == []


# --- programs ----------------------------------------------------------------------------------

def test_program_in_an_unknown_directory_stays_refused(session):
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


# --- the refusal names what matters ------------------------------------------------------------

@pytest.mark.parametrize("shape", _KEPT)
def test_leftover_that_stays_refused_says_what_to_do(session, shape):
    leftover, text, rewritten = _KEPT[shape]
    error = _refusal(text, session)
    assert f"`{leftover}`" in error and "Split it into simpler commands, or move it in front of the `cd`" in error
    assert _UNKNOWN_DIR not in error and "absolute path" not in error
    assert _error(rewritten, session) is None


def test_refusal_names_the_script_instead_of_the_leftover(session):
    error = _refusal(f'cd "$WORK"\n{_LEFTOVER}\nbash "$TOOLS/deploy.sh"', session)
    assert "`$TOOLS/deploy.sh`" in error and "`>/dev/null`" not in error


def test_a_restart_in_a_known_script_is_named_before_any_leftover(session):
    helper = _script(session.parent / "tools" / "helper", "hermes gateway restart")
    assert _LIFECYCLE in _refusal(f'cd "$WORK"\n{_LEFTOVER}\n{shlex.quote(str(helper))}', session)


def test_code_fed_to_a_shell_is_not_taken_for_a_leftover(session):
    """The 29th refusal of the log: `<` stands for a script nobody scanned."""
    for command in ('bash < "$TOOLS/deploy.sh"', 'source <(cat "$TOOLS/deploy.sh")', 'bash <"$TOOLS/deploy.sh"'):
        assert _UNKNOWN_DIR in _refusal(f'cd "$WORK"\n{command}', session)
