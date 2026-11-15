"""fork: werkbank (WB-1541) — every skill change is one git commit in its skills folder.

Spec 2026-11-14 §3.5: the shared skill folder is a git repository; each
``skill_manage`` mutation becomes one commit there, so the owner's weekly
overview (Werkbank ``bin/wb skills-gemeinsam woche``) reads plain ``git log``.

Only a skills ROOT that is itself a git top-level commits (``<root>/.git``):
project skill folders inside a project repo are left to that project's own
flow. Only the touched skill's directory is staged and committed (named
paths, never ``-A`` on the whole tree). A batch defers its per-op commits and
commits once after it succeeded; a rolled-back batch commits nothing.

Best-effort by design: a failed commit never fails the skill write, it is
reported in the tool result (``git_commit``) so the admin sees it.
"""
from __future__ import annotations

import contextvars
import fcntl
import logging
import os
import re
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

logger = logging.getLogger(__name__)

IDENTITY = ("-c", "user.name=hermes", "-c", "user.email=hermes@local")
_TICKET_RE = re.compile(r"^(WB-\d+|task:[\w.\-]+)$")
# (skill name, skill dir, action) collected while a batch runs; None = commit at once.
_DEFERRED: contextvars.ContextVar[Optional[List[Tuple[str, Path, str]]]] = contextvars.ContextVar(
    "hermes_skill_git_deferred", default=None)


def repo_root_for(skill_dir: Path) -> Optional[Path]:
    """The skills root above *skill_dir* that is its own git top-level, or None."""
    try:
        from agent.skill_utils import get_all_skills_dirs
        roots = [Path(r).resolve() for r in get_all_skills_dirs()]
    except Exception:  # noqa: BLE001
        return None
    target = Path(skill_dir).resolve()
    for root in roots:
        try:
            target.relative_to(root)
        except ValueError:
            continue
        if target != root and (root / ".git").exists():
            return root
    return None


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(["git", *IDENTITY, "-C", str(root), *args], capture_output=True,
                          text=True, timeout=30, env=env, check=check)


@contextmanager
def _repo_lock(root: Path) -> Iterator[None]:
    lock = root / ".git" / "hermes-skill-commit.lock"
    with open(lock, "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _message(changes: List[Tuple[str, Path, str]], session_id: Optional[str]) -> str:
    names = list(dict.fromkeys(name for name, _d, _a in changes))
    actions = list(dict.fromkeys(action for _n, _d, action in changes))
    subject = f"skill {'+'.join(actions)}: {', '.join(names)}"
    trailers = [f"Skill: {name}" for name in names]
    ticket = (os.environ.get("WERKBANK_TICKET_ID") or "").strip()
    if _TICKET_RE.match(ticket):
        trailers.append(f"Ticket: {ticket}")
    if session_id:
        trailers.append(f"Hermes-Session: {session_id}")
    return subject[:200] + "\n\n" + "\n".join(trailers) + "\n"


def commit(changes: List[Tuple[str, Path, str]], session_id: Optional[str] = None) -> Optional[dict]:
    """Commit the skill dirs of *changes* — one commit per git root. Returns
    ``{"sha": …}`` / ``{"error": …}`` for the tool result, None when no root is a repo."""
    by_root: dict = {}
    for name, skill_dir, action in changes:
        root = repo_root_for(skill_dir)
        if root is not None:
            by_root.setdefault(root, []).append((name, Path(skill_dir), action))
    if not by_root:
        return None
    out: dict = {}
    for root, items in by_root.items():
        rels = sorted({str(Path(d).resolve().relative_to(root)) for _n, d, _a in items})
        try:
            with _repo_lock(root):
                _git(root, "add", "-A", "--", *rels)
                if _git(root, "diff", "--cached", "--quiet", "--", *rels, check=False).returncode == 0:
                    continue
                _git(root, "commit", "-q", "--no-verify", "-m", _message(items, session_id), "--", *rels)
                out["sha"] = _git(root, "rev-parse", "HEAD").stdout.strip()
        except Exception as exc:  # noqa: BLE001 — the write already happened; say so, don't undo
            detail = getattr(exc, "stderr", "") or str(exc)
            logger.warning("skill git commit failed in %s: %s", root, detail)
            out["error"] = f"git-Commit im Skill-Ordner fehlgeschlagen: {str(detail).strip()[-300:]}"
    return out or None


def record(name: str, skill_dir: Optional[Path], action: str, session_id: Optional[str] = None) -> Optional[dict]:
    """After one successful mutation: commit now, or queue it while a batch runs."""
    if skill_dir is None:
        return None
    pending = _DEFERRED.get()
    if pending is not None:
        pending.append((name, Path(skill_dir), action))
        return None
    return commit([(name, Path(skill_dir), action)], session_id)


@contextmanager
def deferred() -> Iterator[List[Tuple[str, Path, str]]]:
    """Collect the per-op commits of a batch; the caller commits them on success."""
    pending: List[Tuple[str, Path, str]] = []
    token = _DEFERRED.set(pending)
    try:
        yield pending
    finally:
        _DEFERRED.reset(token)
