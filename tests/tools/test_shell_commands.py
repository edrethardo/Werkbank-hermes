"""The strict shell reader: right about what it reads, silent about everything else (WB-1837)."""

from __future__ import annotations

import pytest

from tools.shell_commands import read_shell_commands


def _commands(text: str) -> list[list[str]] | None:
    reading = read_shell_commands(text)
    return None if reading is None else reading.commands


@pytest.mark.parametrize(("text", "commands"), [
    ("ls -l; pwd\nid && true || false | wc &", [["ls", "-l"], ["pwd"], ["id"], ["true"], ["false"], ["wc"]]),
    ("ls >/dev/null 2>&1 -l 2>> /dev/null", [["ls", "-l"]]),
    (">/dev/null ls", [["ls"]]),
    ("echo a#b # no word ' \" $(\nls", [["echo", "a#b"], ["ls"]]),
    ("echo 'a \\ b' \"c 'd' (é)\" '' *.py ~/x", [["echo", "a \\ b", "c 'd' (é)", "", "*.py", "~/x"]]),
    ("X=1 Y='a b' Z=", []),
    ("echo $X $1 $@ ${X} ${X[0]} ${X:-y} \"a${X}b\"",
     [["echo", "$X", "$1", "$@", "${X}", "${X[0]}", "${X:-y}", "a${X}b"]]),
    ("if true; then ls; fi", [["if", "true"], ["then", "ls"], ["fi"]]),  # for the caller to refuse
])
def test_commands_and_their_words(text, commands):
    assert _commands(text) == commands


def test_quotes_nest_inside_substitutions():
    text = 'D=$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd); ls "$(basename "$D/x y")" "$D"'
    assert _commands(text) == [
        ["readlink", "-f", "$0"], ["dirname", '$(readlink -f "$0")'], ["cd", '$(dirname "$(readlink -f "$0")")/..'],
        ["pwd"], ["basename", "$D/x y"], ["ls", '$(basename "$D/x y")', "$D"],
    ]


def test_assigned_variables_are_reported():
    assert read_shell_commands("A=1; PATH+=:x\nB=$(C=2; pwd)").assigned == {"A", "B", "C", "PATH"}


@pytest.mark.parametrize("text", [
    # unfinished or out of place
    "echo 'a", 'echo "a', "echo $(ls", "ls )", "ls;;", "; ls", "&& ls", "ls & ; ls", "ls |& wc",
    # grammar it does not know
    "( ls )", "((1))", "{ls}", "[ -f x ]", "! ls", "ls ^ wc", "f() { ls; }", "a=(x y)", "ls @(a|b)", "A=1 ls",
    "cat <<EOF\nx\nEOF", "cat <<<x", "cat <x", "cat <(ls)", "echo `ls`", "l\\s", "ls \\\n -l", 'echo "\\$X"',
    # redirections that may write a file, or set a variable
    "ls >x", 'ls >>"$X"', "ls >|/dev/null", "ls <>x", "ls >&x", "ls >/dev/nullx", "ls >/dev/null/../x",
    "ls >/dev/null$X", "ls > >(cat)", "ls {a[X]}>/dev/null",
    # expansions that evaluate or assign, and code kept as text
    "echo $((1+2))", "echo $[1]", "echo $'a'", 'echo $"a"', "echo ${X@P}", "echo ${!X}", "echo ${X[Y]}", "echo ${X:Y}",
    "echo ${X:=y}", "echo ${X:-$(pwd)}", "echo ${ pwd; }", "echo $X[Y]", 'echo "$X[Y]"', "echo '$(ls)'", "echo '$'",
    "echo '`ls`'",
    # read differently from shell to shell
    "echo $(ls # )\n)", "ls\r\n", "ls\u00a0-l", "ls é", "ls\x00",
    # another interpreter, other shell options, too deep
    "#!/usr/bin/env python3\nls", "\n#!/usr/bin/env python3\nls", "#!/bin/zsh\nls", "#!/bin/bash -x\nls",
    "$(ls " * 200 + "pwd" + ")" * 200,
])
def test_gives_up_on_what_it_does_not_know(text):
    assert read_shell_commands(text) is None


@pytest.mark.parametrize("shebang", ["#!/bin/sh", "#!/bin/bash -eu", "#!/usr/bin/env bash", "# !/usr/bin/env python3"])
def test_reads_a_shell_script(shebang):
    assert _commands(f"{shebang}\nls\n") == [["ls"]]
