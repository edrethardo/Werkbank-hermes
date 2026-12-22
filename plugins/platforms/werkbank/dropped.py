"""Board messages the gateway accepted and will never run (``user.dropped``), kept for the owner (WB-1825).

The event names only the id and the reason. The plugin is the one place that has the message's text
(already masked by the secret intake, ``server._secret_intake``), so it keeps the dropped ones per
``session_key`` until the owner sends them again or discards them, and the snapshot shows them on every
device. Nothing of it has to live in a browser.

* ``remember`` — every message handed to the gateway, in memory only, bounded: the text a later
  ``user.dropped`` needs.
* ``drop`` — it becomes a held entry. ``save`` writes the session's file: ``<home>/plugin-data/werkbank/
  dropped/<sha256 of the key>.json`` (directory 0700, file 0600), so it outlives a restart and ``/new``.
* ``take`` / ``settle`` — sending it again. While it is on its way the entry is marked on disk and not
  shown; a gateway that dies in between shows it again with the reason ``error`` (it may have arrived).
* An entry that was sent again, discarded or ran after all leaves its id behind (no text): a card still
  open on another device gets a 409 then, also after a restart, never a second turn.

Bounded: ``MAX_ENTRIES`` and ``MAX_TEXT_BYTES`` per session (the oldest lose their text, a text is never
cut), ``MAX_AGE_S``, ``MAX_SESSIONS``. No text and no key ever goes to a log line.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import stat
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .keyfile import KeyFileError, _tighten_dir, key_dir

logger = logging.getLogger("plugins.platforms.werkbank")

MAX_ENTRIES = 50                    # held messages of one session
MAX_TEXT_BYTES = 1024 * 1024        # UTF-8 bytes of their texts together (one text is at most 800 KB)
MAX_AGE_S = 14 * 24 * 3600
MAX_SESSIONS = 64
MAX_GONE = 200                      # ids of a session that left (sent again, discarded), without text
MAX_PENDING = 256                   # messages handed to the gateway whose text is kept in memory
MAX_PENDING_CHARS = 8_000_000
MAX_FILE = 16 * 1024 * 1024         # a larger file is not ours
_SWEEP_S = 3600
_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")     # = server.ID_RE
_FILE_FIELDS = ("id", "name", "type", "size", "kind", "poster")

NONE, HELD, GONE = "none", "held", "gone"


class _Session:
    def __init__(self) -> None:
        self.items: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()   # id -> entry, oldest drop first
        self.gone: "OrderedDict[str, float]" = OrderedDict()             # id -> when it left
        self.touched = 0.0

    def leave(self, cmid: str, now: float) -> None:
        self.items.pop(cmid, None)
        self.gone.pop(cmid, None)
        self.gone[cmid] = self.touched = now
        while len(self.gone) > MAX_GONE:
            self.gone.popitem(last=False)


def _bytes(text: Optional[str]) -> int:
    return len((text or "").encode("utf-8", "replace"))


def _number(value: Any) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


class Dropped:
    """Thread-safe. ``_lock`` guards the memory and is held only briefly (``drop`` is called under the ring
    buffers' lock); ``_io`` orders the file writes, each with the newest state."""

    def __init__(self, home: Path, clock: Callable[[], float] = time.time) -> None:
        self.folder = key_dir(Path(home)) / "dropped"
        self.clock = clock
        self._lock = threading.Lock()
        self._io = threading.Lock()
        self._sessions: Dict[str, _Session] = {}
        self._pending: "OrderedDict[Tuple[str, str], Dict[str, Any]]" = OrderedDict()
        self._pending_chars = 0
        self._swept = 0.0
        self._load()
        self._sweep()

    # -- a message goes to the gateway ----------------------------------------------------------
    def remember(self, session_key: str, cmid: str, text: Optional[str], files: Iterable[Dict[str, Any]]) -> None:
        """*text* masked, or ``None`` when the masking failed: then the entry has no text."""
        entry = {"text": text, "ts": self.clock(),
                 "files": [{k: f[k] for k in _FILE_FIELDS if k in f} for f in files]}
        with self._lock:
            self._forget(session_key, cmid)
            self._pending[(session_key, cmid)] = entry
            self._pending_chars += len(text or "")
            while len(self._pending) > MAX_PENDING or (self._pending_chars > MAX_PENDING_CHARS
                                                       and len(self._pending) > 1):
                self._forget(*next(iter(self._pending)))

    def _forget(self, session_key: str, cmid: str) -> Dict[str, Any]:
        entry = self._pending.pop((session_key, cmid), None) or {}
        self._pending_chars -= len(entry.get("text") or "")
        return entry

    # -- user.dropped ---------------------------------------------------------------------------
    def drop(self, session_key: str, cmid: Any, reason: Any) -> None:
        """Memory only (:meth:`save` follows). A drop of a message being sent again replaces its entry."""
        if not isinstance(cmid, str) or not _ID_RE.fullmatch(cmid):
            return
        now = self.clock()
        with self._lock:
            session = self._sessions.setdefault(session_key, _Session())
            old = session.items.pop(cmid, None) or {}
            entry = self._forget(session_key, cmid) or old
            session.gone.pop(cmid, None)
            session.items[cmid] = {"text": entry.get("text"), "files": list(entry.get("files") or []),
                                   "ts": entry.get("ts") or now, "dropped_at": now,
                                   "reason": str(reason or "")[:60], "sending": False}
            session.touched = now
            while len(session.items) > MAX_ENTRIES:
                session.items.popitem(last=False)
                logger.warning("werkbank: more than %d dropped messages in one chat, the oldest one went", MAX_ENTRIES)
            size = sum(_bytes(e["text"]) for e in session.items.values())
            for item in session.items.values():
                if size <= MAX_TEXT_BYTES:
                    break
                size -= _bytes(item["text"])
                item["text"] = None

    # -- sent again -----------------------------------------------------------------------------
    def take(self, session_key: str, cmid: str) -> str:
        """The board sends *cmid*: ``held`` (its entry is on its way now, :meth:`settle` follows), ``gone``
        (it was sent again or discarded before: refuse it) or ``none`` (an ordinary message)."""
        with self._lock:
            session = self._sessions.get(session_key)
            if session is None:
                return NONE
            if cmid in session.gone:
                return GONE
            if cmid not in session.items:
                return NONE
            session.items[cmid]["sending"] = True
        self.save(session_key)
        return HELD

    def settle(self, session_key: str, cmid: str, accepted: bool) -> None:
        """The outcome of a ``held`` send. An entry that was dropped again meanwhile is a new one and stays."""
        with self._lock:
            session = self._sessions.get(session_key)
            entry = session.items.get(cmid) if session else None
            if entry is None or not entry["sending"]:
                return
            if accepted:
                session.leave(cmid, self.clock())
            else:
                entry["sending"] = False
        self.save(session_key)

    def ran(self, session_key: str, cmids: Iterable[Any]) -> None:
        """These ids did reach the session (a ``user.message``, a history row): nothing to decide any more."""
        with self._lock:
            session = self._sessions.get(session_key)
            hit = [c for c in cmids if c in session.items and not session.items[c]["sending"]] if session else []
            for cmid in hit:
                session.leave(cmid, self.clock())
        if hit:
            self.save(session_key)

    # -- discarded ------------------------------------------------------------------------------
    def discard(self, session_key: str, cmid: str) -> Optional[List[str]]:
        """The upload ids of the discarded entry; ``None`` when there is none (or it is being sent)."""
        with self._lock:
            session = self._sessions.get(session_key)
            entry = session.items.get(cmid) if session else None
            if entry is None or entry["sending"]:
                return None
            session.leave(cmid, self.clock())
        self.save(session_key)
        return [f["id"] for f in entry["files"] if isinstance(f.get("id"), str)]

    # -- read -----------------------------------------------------------------------------------
    def public(self, session_key: str, uploads: Any = None) -> List[Dict[str, Any]]:
        """The snapshot's ``dropped``. ``available``: the file can still be sent (uploads live in the
        plugin process and are deleted after a while)."""
        self._sweep()
        with self._lock:
            session = self._sessions.get(session_key)
            items = [(c, dict(e)) for c, e in session.items.items() if not e["sending"]] if session else []
        return [{"client_message_id": cmid, "text": e["text"], "reason": e["reason"], "ts": e["ts"],
                 "dropped_at": e["dropped_at"],
                 "attachments": [{**f, "available": bool(uploads is not None and uploads.file(session_key, f.get("id")))}
                                 for f in e["files"]]}
                for cmid, e in items]

    # -- age and sessions -----------------------------------------------------------------------
    def _sweep(self) -> None:
        """At most hourly, over all sessions: texts nobody looks at do not outlive ``MAX_AGE_S`` on disk."""
        now = self.clock()
        with self._lock:
            if self._swept and now - self._swept < _SWEEP_S:
                return
            self._swept = now
            changed = []
            for key, session in self._sessions.items():
                old = [c for c, e in session.items.items() if now - e["dropped_at"] > MAX_AGE_S and not e["sending"]]
                stale = [c for c, at in session.gone.items() if now - at > 2 * MAX_AGE_S]
                for cmid in old:
                    session.leave(cmid, now)
                for cmid in stale:
                    del session.gone[cmid]
                if old or stale:
                    changed.append(key)
        for key in changed:
            self.save(key)

    # -- disk -----------------------------------------------------------------------------------
    def _path(self, session_key: str) -> Path:
        return self.folder / (hashlib.sha256(session_key.encode("utf-8", "replace")).hexdigest()[:32] + ".json")

    def save(self, session_key: str) -> None:
        """Write the session's file. A disk that refuses is logged; the memory stays right."""
        with self._io:
            with self._lock:
                victims = [session_key]
                if len(self._sessions) > MAX_SESSIONS:
                    order = sorted((k for k in self._sessions if k != session_key),
                                   key=lambda k: (bool(self._sessions[k].items), self._sessions[k].touched))
                    victims += order[:len(self._sessions) - MAX_SESSIONS]
                    for key in victims[1:]:
                        del self._sessions[key]
                session = self._sessions.get(session_key)
                data = None
                if session is not None and (session.items or session.gone):
                    data = json.dumps({"v": 1, "session_key": session_key, "touched": session.touched,
                                       "items": [{"id": c, **e} for c, e in session.items.items()],
                                       "gone": list(session.gone.items())}).encode("ascii")
                elif session is not None:
                    del self._sessions[session_key]
            try:
                for key in victims[1:] if data is not None else victims:
                    self._path(key).unlink(missing_ok=True)
                if data is not None:
                    self._write(self._path(session_key), data)
            except (OSError, KeyFileError) as exc:
                logger.warning("werkbank: dropped messages not written to disk (%s)", type(exc).__name__)

    def _write(self, path: Path, data: bytes) -> None:
        _tighten_dir(self.folder.parent)
        _tighten_dir(self.folder)
        tmp = self.folder / f".{path.name}.{secrets.token_hex(4)}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def _load(self) -> None:
        try:
            names = sorted(os.listdir(self.folder))
        except OSError:
            return
        for name in names:
            path = self.folder / name
            if name.startswith("."):                 # a write the last process did not finish
                try:
                    path.unlink()
                except OSError:
                    pass
                continue
            try:
                key, session = self._read(path)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                logger.warning("werkbank: a file of dropped messages is not readable, ignored")
                continue
            if self._path(key) == path:
                self._sessions[key] = session

    @staticmethod
    def _read(path: Path) -> Tuple[str, _Session]:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE:
                raise ValueError("not a store file")
            data = json.loads(handle.read(MAX_FILE).decode("utf-8"))
        session = _Session()
        session.touched = _number(data.get("touched"))
        for e in data["items"]:
            if not isinstance(e, dict) or not isinstance(e.get("id"), str) or not _ID_RE.fullmatch(e["id"]):
                continue
            session.items[e["id"]] = {
                "text": e["text"] if isinstance(e.get("text"), str) else None,
                "files": [{k: f[k] for k in _FILE_FIELDS if k in f} for f in e.get("files") or []
                          if isinstance(f, dict)],
                "ts": _number(e.get("ts")), "dropped_at": _number(e.get("dropped_at")),
                # the process ended while it was being sent again: it may have arrived
                "reason": "error" if e.get("sending") else str(e.get("reason") or "")[:60], "sending": False}
        for cmid, at in data["gone"]:
            if isinstance(cmid, str):
                session.gone[cmid] = _number(at)
        return data["session_key"], session
