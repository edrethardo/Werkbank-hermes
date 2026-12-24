"""fork: werkbank (WB-1834) — growth limit for SKILL.md: ``skills.growth_limit_chars`` (0 = off).

Skills only ever grew: a new lesson is appended and nothing asks for an old one to go until the hard cap
(``MAX_SKILL_CONTENT_CHARS``) stops the file. With the limit set to N, one ``skill_manage`` call may not leave
a SKILL.md longer than N characters AND longer than it was before that call. Shorter or equal always passes,
so a skill that is already over N stays editable.

The unit is the CALL, never the op: the refusal asks for ``operations=[shorten, add]``, which a per-op
comparison would refuse. ``_guarded_write`` reports every write here. The last op of a call is judged before it
touches the disk; what earlier ops wrote is judged by ``_skill_manage_batch`` after the last op and before the
git commit, and a refusal rolls the whole batch back. The dashboard and /journey editors call the handlers
without ``skill_manage``: those are the user's own edits and are not judged.
"""
from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from agent.skill_utils import is_skill_support_path
from hermes_cli.config import cfg_get, load_config_readonly

logger = logging.getLogger(__name__)


def growth_limit_chars() -> int:
    """``skills.growth_limit_chars``; 0 = off. Anything but a whole number >= 0 counts as off, with a warning:
    a typo must neither block every skill write nor disable the limit unnoticed."""
    try:
        value = cfg_get(load_config_readonly(), "skills", "growth_limit_chars", default=0)
    except Exception:
        logger.warning("skills.growth_limit_chars could not be read; the growth limit is off", exc_info=True)
        return 0
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    logger.warning("skills.growth_limit_chars must be a whole number >= 0, got %r; the growth limit is off", value)
    return 0


class GrowthCall:
    """The SKILL.md files one ``skill_manage`` call writes: their length before the call and now."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.last_op = True  # _skill_manage_batch keeps this False until its last op runs
        self._files: dict[Path, tuple[str, int, int]] = {}  # real path -> (label, before the call, now)

    def note(self, path: Path, label: str, before: int, now: int) -> None:
        if path in self._files:  # a later op of this call: what counts is the length before the first one
            before = self._files[path][1]
        self._files[path] = (label, before, now)

    def refusal(self) -> str | None:
        """Why this call may not stand, or None. Only meaningful once no later op can change a length."""
        grown = [f"{label} has {before:,} characters today and would have {now:,} (+{now - before:,})"
                 for label, before, now in self._files.values() if now > self.limit and now > before]
        if not grown:
            return None
        return (f"{'; '.join(grown)}. The limit is {self.limit:,} (skills.growth_limit_chars): above it a SKILL.md "
                "may only keep its length or get shorter. In the same call, first shorten or remove an existing "
                "rule or move details to references/, then add the new one.")


_CALL: ContextVar[GrowthCall | None] = ContextVar("hermes_skill_growth_call", default=None)


@contextmanager
def skill_manage_call() -> Iterator[GrowthCall]:
    """Scope of one ``skill_manage`` call. The ops of a batch run through ``skill_manage`` again and join the
    batch's scope instead of opening their own, which is what makes the call the unit."""
    if (outer := _CALL.get()) is not None:
        yield outer
        return
    call = GrowthCall(growth_limit_chars())
    token = _CALL.set(call)
    try:
        yield call
    finally:
        _CALL.reset(token)


def _skill_md_path(skill_dir: Path, target: Path) -> Path | None:
    """The real SKILL.md a write to *target* changes, or None for a supporting file. Compared resolved: a write
    through an in-skill symlink (``references/main.md -> ../SKILL.md``) lands in SKILL.md too. ``<x>/SKILL.md``
    counts as well, it is the root file of a nested skill."""
    real = target.resolve()
    if real == (skill_dir / "SKILL.md").resolve():
        return real
    return real if target.name == "SKILL.md" and not is_skill_support_path(target) else None


def refuse_write(name: str, skill_dir: Path, target: Path, label: str, before: str | None, content: str) -> str | None:
    """Note one write that is about to happen; the refusal text when it is the call's last op and the call would
    leave a SKILL.md too long. *before* is the text on disk, None for a new file."""
    call = _CALL.get()
    if call is None or not call.limit:
        return None
    if (path := _skill_md_path(skill_dir, target)) is None:
        return None
    call.note(path, f"{label} of '{name}'", len(before or ""), len(content))
    return call.refusal() if call.last_op else None
