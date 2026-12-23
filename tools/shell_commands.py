"""Which commands does a simple shell text run? A strict reader that gives up instead of guessing.

``shlex`` splits a line without knowing shell grammar. In ``"$(dirname "$(readlink -f "$0")")/.."``
it ends the string at the second quote and hands out ``)/..`` as a word of its own, and behind
``$(ls) >/dev/null`` it leaves ``>/dev/null`` where a command would stand. ``read_shell_commands``
follows quotes and substitutions the way a shell does.

The grammar is small on purpose: lists of simple commands, assignments, ``$name``, ``$(…)``, comments
and redirections to ``/dev/null``. Anything else gives None: compound commands, functions, subshells,
arrays, arithmetic, backticks, backslashes, heredocs, every other redirection. None means "unknown",
never "no commands". Reserved words (``if``, ``then``) come back as command names, so a caller may
only trust a reading in which it knows every command name.
"""

from __future__ import annotations

import re
from typing import NamedTuple, Optional


class ShellReading(NamedTuple):
    """Every command of a text as its words, and the names of the variables the text assigns. Words
    lose their quotes; an expansion keeps its source text, so a ``$`` in a word is always one."""

    commands: list[list[str]]
    assigned: set[str]


class _Unclear(Exception):
    """The text holds something outside the small grammar."""


_MAX_NESTING = 32
_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_SHEBANG_RE = re.compile(r"#![ \t]*(?:/usr)?/bin/(?:env[ \t]+)?(?:ba|da)?sh(?:[ \t]+-[eu]+)?[ \t]*")
_BLANKS_RE = re.compile(r"[ \t]*")
_COMMENT_RE = re.compile(r"#[^\n]*")
_ASSIGNMENT_RE = re.compile(rf"({_NAME})\+?=")
# Unquoted characters that mean the same in every shell. No braces or brackets: `ls {a[x]}>/dev/null` and
# zsh's `$a[x]` evaluate what x holds, which can run a command.
_PLAIN_RE = re.compile(r"[A-Za-z0-9_./:=,@%+~*?#-]+")
# A `$` or backtick kept as text may be evaluated later on: `RANDOM='a[$(cmd)]'`, `[ -v 'a[$(cmd)]' ]`.
_SINGLE_QUOTED_RE = re.compile(r"'[^'$`]*'")
_IN_DOUBLE_QUOTES_RE = re.compile(r"[^\"\\$`]+")
# No ${!x}, ${a[x]}, ${x:y} or ${x@P}, which evaluate what a variable holds, and no ${x:=y}, which assigns.
_PARAMETER_RE = re.compile(
    rf"\$(?:{_NAME}(?!\w)|[0-9@*#?-]|\{{(?:{_NAME}|[0-9@*])(?:\[[0-9]+\]|:?-[A-Za-z0-9_./-]*)?\}})(?!\[)"
)
_REDIRECT_RE = re.compile(r"[0-9]*(?:>>?[ \t]*/dev/null|>&[0-9])(?=[ \t\n;&|)]|$)")
_OPERATOR_RE = re.compile(r"&&|\|\||[;&|\n]")


class _Reader:
    """Recursive descent over ``text``; ``pos`` is the next unread character."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0
        self.depth = 0
        self.reading = ShellReading([], set())

    def _char(self) -> str:
        return self.text[self.pos : self.pos + 1]

    def _take(self, pattern: re.Pattern[str]) -> Optional[re.Match[str]]:
        """Consume *pattern* at the current position, if it stands there."""
        match = pattern.match(self.text, self.pos)
        if match is not None:
            self.pos = match.end()
        return match

    def _expect(self, pattern: re.Pattern[str]) -> str:
        match = self._take(pattern)
        if match is None:
            raise _Unclear(self.text[self.pos : self.pos + 20])
        return match.group()

    def _skip_blanks(self) -> None:
        """Blanks, and a comment up to its newline."""
        self._take(_BLANKS_RE)
        comment = self._take(_COMMENT_RE)
        if comment is None:
            return
        if self.depth:
            raise _Unclear("shells disagree whether a `)` in a comment ends the substitution")
        if comment.group().startswith("#!") and not _SHEBANG_RE.fullmatch(comment.group()):
            raise _Unclear("another interpreter, or a shell with other options")

    def read_list(self, end: str) -> None:
        """Commands up to and including *end*: '' for the end of the text, or the ')' of ``$(…)``."""
        while True:
            self._skip_blanks()
            while self._char() == "\n":
                self.pos += 1
                self._skip_blanks()
            if self._char() == end:
                self.pos += len(end)
                return
            self._command()
            if self._char() != end:
                self._expect(_OPERATOR_RE)

    def _command(self) -> None:
        start = self.pos
        words: list[str] = []
        assigned = False
        while True:
            self._skip_blanks()
            if self._take(_REDIRECT_RE):
                continue
            if self._char() in ("", "\n", ";", "&", "|", ")"):
                break
            if self._char() == ">":
                raise _Unclear("a redirection that may write a file")
            if not words and (assignment := self._take(_ASSIGNMENT_RE)):
                assigned = True
                self.reading.assigned.add(assignment.group(1))
                self._word()
            else:
                words.append(self._word())
        if self.pos == start or (words and assigned):
            raise _Unclear("empty command, or a variable set for one command only")
        if words:
            self.reading.commands.append(words)

    def _word(self) -> str:
        """The word at the current position; '' when none stands there (``name=``)."""
        parts: list[str] = []
        while (char := self._char()) not in ("", " ", "\t", "\n", ";", "&", "|", ")", ">"):
            if char == "'":
                parts.append(self._expect(_SINGLE_QUOTED_RE)[1:-1])
            elif char == '"':
                parts.append(self._double_quoted())
            elif char == "$":
                parts.append(self._expansion())
            else:
                parts.append(self._expect(_PLAIN_RE))
        return "".join(parts)

    def _double_quoted(self) -> str:
        self.pos += 1
        parts: list[str] = []
        while (char := self._char()) != '"':
            parts.append(self._expansion() if char == "$" else self._expect(_IN_DOUBLE_QUOTES_RE))
        self.pos += 1
        return "".join(parts)

    def _expansion(self) -> str:
        """Source text of ``$name``, ``${name}`` or ``$(…)``, whose commands are read as well."""
        start = self.pos
        if not self._take(_PARAMETER_RE):
            if not self.text.startswith("$(", start) or self.depth == _MAX_NESTING:
                raise _Unclear("unknown expansion, or nested too deeply")
            self.pos += 2
            self.depth += 1
            self.read_list(")")
            self.depth -= 1
        return self.text[start : self.pos]


def read_shell_commands(text: str) -> Optional[ShellReading]:
    """Every command *text* runs, or None when any part of it is outside the small grammar."""
    reader = _Reader(text)
    try:
        reader.read_list("")
    except _Unclear:
        return None
    return reader.reading
