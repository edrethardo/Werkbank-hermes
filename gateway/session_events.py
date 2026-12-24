"""Ordered per-session event stream of gateway turns for plugins (fork: werkbank-chat).

Every gateway turn — Telegram, Discord, a plugin-injected message — passes the same fire sites
(``gateway/run_turn_runner.py``, the inbound/busy funnels, the approval and clarify primitives).
They call :func:`emit`, which stamps each event with a per-``session_key`` core sequence
``core_seq`` (1, 2, 3, … gap-free for the process lifetime) and hands it to each subscriber of the
``on_gateway_session_event`` plugin hook through that subscriber's own queue and worker thread, so
plugin code never runs on the agent or event-loop thread.

Back-pressure is explicit, never silent: a subscriber queue holds at most :data:`QUEUE_CAP`
events. Events that arrive while it is full (or that could not be handed to it at all) are
counted per session and, as soon as there is room again, replaced by ONE ``overflow`` event
``{dropped, first_seq, last_seq, queue_cap}`` that is delivered before anything that came after
the gap. The subscriber sees the hole in ``core_seq`` and the reason for it, and re-syncs (the
Werkbank plugin raises its epoch). An ``overflow`` event itself has ``core_seq: None``: it is not
part of the session's sequence, it describes a span of it (``first_seq..last_seq``, inclusive).

A subscriber's worker survives a callback that raises ``Exception`` or ``SystemExit`` (same
isolation as ``invoke_hook``). If the worker thread dies anyway (``KeyboardInterrupt`` raised by
plugin code, or the thread could not be started), the next :func:`emit` starts a new worker on
the SAME queue: nothing that was queued is dropped.

``user.message`` is emitted exactly once per inbound ``MessageEvent`` object, at the first place
that admits it (``turn``), steers it into the running turn (``nachgeschoben``) or parks it for a
later turn (``eingereiht``). Every writer of the adapter's pending slot / FIFO announces through
:func:`user_message`, which marks the event so a later stage (the queued message finally running
as a turn) does not announce it again; the turn that runs it carries its id in
``turn.start.payload.message_id``. Messages merged into one pending turn (Telegram grace window,
photo bursts) each keep their own ``user.message``; the ones folded into an already queued head
carry ``merged_into`` = the head's id.

Without a subscriber the cost is one ``has_hook`` lookup per fire site: no payload is built, no
sequence is advanced, no thread exists.

Callback contract (kwargs; narrow signatures receive only what they declare)::

    event        the full event dict below
    session_key, session_id, platform, origin, type, id, parent_id, payload, core_seq, ts

    event = {"v": 1, "session_key", "session_id", "platform", "origin", "core_seq", "type", "id",
             "parent_id", "ts", "payload": {...}}

Event types: ``user.message`` (delivery turn|nachgeschoben|eingereiht, client_message_id,
``injected_by`` = the injecting plugin's id for a plugin injection), ``user.dropped`` (an accepted
plugin message that will never run: ``client_message_id`` or a notice's ``notice_id``, ``reason``
— fork: werkbank-chat),
``turn.start``, ``text.delta``, ``text.interim``, ``tool.start``, ``tool.progress``, ``tool.end``
(output capped to 4 KB, ``truncated``), ``subagent.start|progress|end``, ``status``,
``approval.request|resolved|expired|cancelled``, ``approval.retried`` (an expired request re-run from
its card: ``tool``, ``delivered_to``, ``exit_code`` — fork: approval-retry), ``clarify.request|resolved|expired``,
``turn.done``, ``turn.stopped``, ``error`` and ``overflow``. Texts live only in memory here; this
module never logs them.
"""

from __future__ import annotations

import contextvars
import json
import re  # fork: werkbank-chat
import logging
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional
import weakref  # upstream SessionEvents (below)
from copy import deepcopy  # upstream SessionEvents (below)

from tui_gateway import event_replay  # upstream SessionEvents (below)
from tui_gateway.transport import FanoutTransport  # upstream SessionEvents (below)

logger = logging.getLogger(__name__)

HOOK = "on_gateway_session_event"
SCHEMA_VERSION = 1
QUEUE_CAP = 10_000  # per subscriber; beyond it an ``overflow`` event replaces the missed span
TEXT_CAP_BYTES = 4096  # tool output / args shown inline; the full text stays in the session DB


# ── subscription gate ───────────────────────────────────────────────────────────────────────


def enabled() -> bool:
    """True when at least one plugin subscribed to :data:`HOOK` (the zero-cost short circuit)."""
    try:
        from hermes_cli.plugins import has_hook
        return bool(has_hook(HOOK))
    except Exception:
        return False


def _callbacks() -> tuple:
    try:
        from hermes_cli.plugins import iter_hook_callbacks
        return tuple(iter_hook_callbacks(HOOK))
    except Exception:
        logger.debug("session event callback lookup failed", exc_info=True)
        return ()


# ── per-subscriber queue ────────────────────────────────────────────────────────────────────


class _Subscriber:
    """One callback's bounded FIFO + worker. ``offer`` never blocks and never drops silently."""

    _thread_factory = threading.Thread  # seam for tests (thread start failure)

    def __init__(self, callback: Callable[..., Any]) -> None:
        self.callback = callback
        self.cond = threading.Condition()
        self.items: deque = deque()
        self.missed: Dict[str, Dict[str, Any]] = {}  # session_key -> overflow accounting
        self.busy = False
        self.stopped = False
        self.thread: Optional[threading.Thread] = None
        self.ensure_running()

    def alive(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def ensure_running(self) -> None:
        """(Re)start the worker on this queue; a failed start leaves the queue intact for the next try."""
        if self.alive() or self.stopped:
            return
        with self.cond:
            self.busy = False
        try:
            thread = self._thread_factory(target=self._run, daemon=True,
                                          name=f"gateway-session-events:{getattr(self.callback, '__name__', 'cb')}")
            thread.start()
        except Exception:
            logger.debug("session event worker could not start; queue kept for the next emit", exc_info=True)
            return
        self.thread = thread

    def offer(self, context: contextvars.Context, event: Dict[str, Any]) -> None:
        with self.cond:
            self._flush_missed_locked(context)
            if len(self.items) >= QUEUE_CAP or self.missed.get(event["session_key"]):
                self.note_missed_locked(event)
                return
            self.items.append((context, event))
            self.cond.notify()

    def note_missed(self, event: Dict[str, Any]) -> None:
        """Account *event* as lost (→ one ``overflow`` later) when it could not be queued."""
        with self.cond:
            self.note_missed_locked(event)

    def note_missed_locked(self, event: Dict[str, Any]) -> None:
        miss = self.missed.setdefault(event["session_key"], {
            "dropped": 0, "first_seq": event["core_seq"], "session_id": event["session_id"],
            "platform": event["platform"], "origin": event["origin"],
        })
        miss["dropped"] += 1
        miss["last_seq"] = event["core_seq"]

    def _flush_missed_locked(self, context: contextvars.Context) -> None:
        # ``overflow`` carries ``core_seq=None``: it is outside the sequence and names the lost span.
        while self.missed and len(self.items) < QUEUE_CAP:
            key = next(iter(self.missed))
            miss = self.missed.pop(key)
            self.items.append((context, _envelope(
                key, miss["session_id"], miss["platform"], miss["origin"], None, "overflow", None, None,
                {"dropped": miss["dropped"], "first_seq": miss["first_seq"], "last_seq": miss["last_seq"],
                 "queue_cap": QUEUE_CAP},
            )))
            self.cond.notify()

    def _run(self) -> None:
        while True:
            with self.cond:
                while not self.items and not self.stopped:
                    self.cond.wait()
                if self.stopped and not self.items:
                    return
                context, event = self.items.popleft()
                self._flush_missed_locked(context)
                self.busy = True
            try:
                context.copy().run(self._deliver, event)
            finally:
                with self.cond:
                    self.busy = False
                    self.cond.notify_all()

    def _deliver(self, event: Dict[str, Any]) -> None:
        from hermes_cli.plugins import get_plugin_manager
        manager = get_plugin_manager()
        kwargs = {"event": event, **{k: event[k] for k in (
            "session_key", "session_id", "platform", "origin", "type", "id", "parent_id", "payload",
            "core_seq", "ts")}}
        try:
            manager._invoke_hook_callback(self.callback, kwargs)
        except (Exception, SystemExit) as exc:  # isolated like invoke_hook: never ends this worker
            try:
                manager._report_hook_failure(HOOK, self.callback, kwargs, exc)
            except Exception:
                logger.debug("session event subscriber failed", exc_info=True)

    def idle(self) -> bool:
        with self.cond:
            return not self.items and not self.missed and not (self.busy and self.alive())

    def stop(self) -> None:
        with self.cond:
            self.stopped = True
            self.cond.notify_all()


@dataclass
class _SessionInfo:
    seq: int = 0
    session_id: Optional[str] = None
    platform: Optional[str] = None


_lock = threading.Lock()  # orders core_seq assignment and hand-off: queue order == seq order
_sessions: Dict[str, _SessionInfo] = {}
_subscribers: Dict[int, _Subscriber] = {}


def _subscribers_for(callbacks: tuple) -> list:
    wanted = {id(cb): cb for cb in callbacks}
    for key in [k for k in _subscribers if k not in wanted]:
        _subscribers.pop(key).stop()
    out = []
    for key, cb in wanted.items():
        sub = _subscribers.get(key)
        if sub is None or sub.callback is not cb:  # new callback (or a recycled id): fresh queue
            if sub is not None:
                sub.stop()
            sub = _subscribers[key] = _Subscriber(cb)
        else:
            sub.ensure_running()  # a dead worker is replaced on the SAME queue: nothing queued is lost
        out.append(sub)
    return out


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _envelope(session_key, session_id, platform, origin, core_seq, type_, id_, parent_id, payload) -> Dict[str, Any]:
    return {
        "v": SCHEMA_VERSION, "session_key": session_key, "session_id": session_id, "platform": platform,
        "origin": origin or platform, "core_seq": core_seq, "type": type_, "id": id_,
        "parent_id": parent_id, "ts": _now(), "payload": dict(payload or {}),
    }


def emit(session_key: Optional[str], session_id: Optional[str], platform: Optional[str], type: str,  # noqa: A002
         id: Optional[str] = None, parent_id: Optional[str] = None,  # noqa: A002
         payload: Optional[Dict[str, Any]] = None, *, origin: Optional[str] = None) -> Optional[int]:
    """Publish one session event; returns its ``core_seq``, or ``None`` when nobody listens.

    ``session_id``/``platform`` may be ``None`` at sites that do not know them (approval wait,
    clarify); the last values seen for ``session_key`` are filled in. Never raises.
    """
    if not session_key or not enabled():
        return None
    try:
        callbacks = _callbacks()
        if not callbacks:
            return None
        context = contextvars.copy_context()
        with _lock:
            subs = _subscribers_for(callbacks)
            info = _sessions.setdefault(session_key, _SessionInfo())
            if session_id:
                info.session_id = str(session_id)
            if platform:
                info.platform = str(platform)
            # Build first, then commit the number: a failure up to here consumes no core_seq.
            event = _envelope(session_key, info.session_id, info.platform, origin, info.seq + 1,
                              type, None if id is None else str(id),
                              None if parent_id is None else str(parent_id), payload)
            info.seq += 1
            for sub in subs:
                try:
                    sub.offer(context, event)
                except Exception:  # numbered but not queued: report it as overflow, never a silent gap
                    logger.debug("session event hand-off failed", exc_info=True)
                    try:
                        sub.note_missed(event)
                    except Exception:
                        logger.debug("session event overflow accounting failed", exc_info=True)
            return info.seq
    except Exception:
        logger.debug("session event emit failed (type=%s)", type, exc_info=True)
        return None


def wait_idle(timeout: float = 5.0) -> bool:
    """Block until every subscriber delivered everything queued (tests, orderly shutdown)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with _lock:
            subs = list(_subscribers.values())
        if all(s.idle() for s in subs):
            return True
        time.sleep(0.005)
    return False


def _reset_for_tests() -> None:
    with _lock:
        subs = list(_subscribers.values())
        _subscribers.clear()
        _sessions.clear()
        _waiting_ids.clear()  # fork: werkbank-chat (WB-1801)
    for sub in subs:
        sub.stop()
        if sub.thread is not None:
            sub.thread.join(timeout=1.0)


# ── payload helpers (redaction + size caps) ─────────────────────────────────────────────────


def _redact(text: Any) -> str:
    """Egress scrub used for every text leaving the gateway (tool args/output, status lines)."""
    try:
        from agent.redact import redact_for_egress
        return redact_for_egress(str(text))
    except Exception:
        return ""


def redact_command(command: Any) -> str:
    """Approval commands are scrubbed exactly like the Telegram card (``_redact_approval_command``)."""
    try:
        from agent.redact import redact_sensitive_text
        return redact_sensitive_text(str(command or ""), force=True)
    except Exception:
        return ""


_REDACT_WINDOW_CHARS = 64 * 1024  # fork: werkbank-chat — only this prefix runs through the redaction regexes
_TRUNCATED_MARK = "[truncated]"  # fork: werkbank-chat
_PEM_END_RE = re.compile(r"-----END[A-Z0-9 ]*-----")  # fork: werkbank-chat — only a complete END closes a block


def _open_secret_field_re() -> "re.Pattern[str]":  # fork: werkbank-chat
    try:  # fork: werkbank-chat
        from agent.redact import _JSON_KEY_NAMES as names  # fork: werkbank-chat
    except Exception:  # fork: werkbank-chat
        names = r"(?:api_?key|token|secret|password)"  # fork: werkbank-chat
    return re.compile(rf'(\\*)"{names}\1"\s*:\s*\1"[^"]*$', re.IGNORECASE)  # fork: werkbank-chat


_OPEN_SECRET_FIELD_RE = _open_secret_field_re()  # fork: werkbank-chat — a secret JSON value cut before its closing quote


def _drop_open_block(text: str) -> tuple[str, bool]:  # fork: werkbank-chat
    """Cut *text* at the first ``-----BEGIN`` behind the last *complete* ``-----END …-----`` marker.

    A PEM block is only recognised (and redacted) as a whole BEGIN…END span; one whose END lies
    behind a cut is plain key material line by line, so nothing from its BEGIN on may be shown. A
    cut END line (``-----END RSA PRIVATE``) does not close a block.
    """
    ends = [m.end() for m in _PEM_END_RE.finditer(text)]  # fork: werkbank-chat
    begin = text.find("-----BEGIN", ends[-1] if ends else 0)  # fork: werkbank-chat
    if begin == -1:  # fork: werkbank-chat
        return text, False  # fork: werkbank-chat
    return text[:begin], True  # fork: werkbank-chat


def _window_head(value: str) -> str:  # fork: werkbank-chat
    """The redaction window of *value*, cut so no line (or token) is split.

    Everything after the window's last line break is dropped: a secret the redactor only knows as
    a whole (a PEM END line, ``"password": "correct horse …"``) is no longer recognised once cut.
    A window without any line break falls back to its last whitespace, minus a trailing secret
    field whose value is still open.
    """
    head = value[:_REDACT_WINDOW_CHARS]  # fork: werkbank-chat
    if value[_REDACT_WINDOW_CHARS] == "\n":  # fork: werkbank-chat
        pass  # fork: werkbank-chat — window ends exactly at a line break
    elif (nl := head.rfind("\n")) != -1:  # fork: werkbank-chat
        head = head[: nl + 1]  # fork: werkbank-chat
    elif not value[_REDACT_WINDOW_CHARS].isspace():  # fork: werkbank-chat
        head = head[: max(head.rfind(" "), head.rfind("\t"), 0)]  # fork: werkbank-chat
    # A secret value may itself contain a line break; the field rule applies on every path.
    open_field = _OPEN_SECRET_FIELD_RE.search(head)  # fork: werkbank-chat
    return head[: open_field.start()] if open_field else head  # fork: werkbank-chat


def _capped(value: Any, limit: int = TEXT_CAP_BYTES) -> tuple[str, bool]:
    """Redacted text of at most *limit* UTF-8 bytes, and whether anything was cut.

    Only a 64 KB prefix is redacted (a multi-MB tool output never runs through the redaction
    regexes). The line that window cut splits is dropped before redaction (a secret cut in half
    is no longer recognised), and so is everything from a ``-----BEGIN`` whose ``-----END`` lies
    behind the window or behind the byte cap. What was dropped that way ends in ``[truncated]``.
    """
    if value is None:
        return "", False
    if not isinstance(value, str):
        try:
            value = json.dumps(value, ensure_ascii=False, default=str)
        except Exception:
            value = str(value)
    if not value:  # fork: werkbank-chat
        return "", False  # fork: werkbank-chat
    truncated = len(value) > _REDACT_WINDOW_CHARS  # fork: werkbank-chat
    if truncated:  # fork: werkbank-chat
        value = _window_head(value)  # fork: werkbank-chat
    # An unterminated PEM block in the window: upstream's redaction now replaces it up to the window's
    # end itself (``[REDACTED PRIVATE KEY]``), so _drop_open_block no longer sees it — still a cut.
    open_pem = value.rfind("-----BEGIN") > value.rfind("-----END")  # fork: werkbank-chat (WB-1801)
    text, marked = _drop_open_block(_redact(value))  # fork: werkbank-chat
    marked = marked or (truncated and open_pem)  # fork: werkbank-chat (WB-1801)
    truncated = truncated or marked  # fork: werkbank-chat
    raw = text.encode("utf-8")  # fork: werkbank-chat
    if len(raw) > limit - (len(_TRUNCATED_MARK) if marked else 0):  # fork: werkbank-chat
        truncated = True  # fork: werkbank-chat
        text, cut_open = _drop_open_block(  # fork: werkbank-chat
            raw[: max(limit - len(_TRUNCATED_MARK), 0)].decode("utf-8", errors="ignore"))  # fork: werkbank-chat
        marked = marked or cut_open  # fork: werkbank-chat
    if truncated and (marked or not text):  # fork: werkbank-chat
        text += _TRUNCATED_MARK  # fork: werkbank-chat
    return text, truncated  # fork: werkbank-chat


def _source_platform(source: Any) -> Optional[str]:
    platform = getattr(source, "platform", None)
    return getattr(platform, "value", None) or (str(platform) if platform else None)


def event_origin(event: Any) -> Optional[str]:
    """Who sent it: the injecting plugin's id, else the platform."""
    meta = getattr(event, "metadata", None) or {}
    if meta.get("hermes_plugin_injection") and meta.get("hermes_plugin_id"):
        return str(meta["hermes_plugin_id"])
    return _source_platform(getattr(event, "source", None))


# ── fire-site helpers ───────────────────────────────────────────────────────────────────────


_ANNOUNCED_ATTR = "_hm_session_event_announced"
_SYNTHETIC_ATTR = "_hm_session_event_synthetic"  # fork: werkbank-chat


def mark_synthetic(event: Any, kind: str) -> Any:  # fork: werkbank-chat
    """Tag a gateway-built prompt (``goal_kickoff``, ``goal_continuation``): its ``user.message``
    carries ``synthetic: <kind>`` so a chat can tell it from a message the user typed."""
    try:  # fork: werkbank-chat
        setattr(event, _SYNTHETIC_ATTR, str(kind))  # fork: werkbank-chat
    except Exception:  # fork: werkbank-chat
        pass  # fork: werkbank-chat
    return event  # fork: werkbank-chat


def _message_ref(event: Any) -> Optional[str]:
    """The id a ``user.message`` is published under: the sender's own id, else the platform id."""
    if event is None:
        return None
    meta = getattr(event, "metadata", None) or {}
    ref = meta.get("client_message_id") or getattr(event, "message_id", None)
    return None if ref is None else str(ref)


_TAKEN_KEY = "hermes_plugin_taken"  # fork: werkbank-chat (WB-1801)
IN_PROCESS_NOTICE_KEY = "hermes_in_process_notice"  # fork: WB-1844 — a completion notice_in_process.py started
# (session key, client_message_id) of plugin messages announced ``eingereiht`` before the gateway took them
_waiting_ids: Dict[tuple, None] = {}  # fork: werkbank-chat (WB-1801)
_WAITING_IDS_CAP = 2048  # fork: werkbank-chat


def _mark_taken(*events: Any) -> None:  # fork: werkbank-chat (WB-1801)
    """The gateway took a plugin-injected message or an in-process completion (a turn, a steer or a queue
    holds it). In the metadata, which a rewritten copy of the event shares; set with or without a listener."""
    for event in events:
        meta = getattr(event, "metadata", None)
        if isinstance(meta, dict) and (meta.get("hermes_plugin_injection") is True
                                       or meta.get(IN_PROCESS_NOTICE_KEY) is True):
            meta[_TAKEN_KEY] = True


def taken_by_gateway(event: Any) -> bool:  # fork: werkbank-chat (WB-1801)
    return bool((getattr(event, "metadata", None) or {}).get(_TAKEN_KEY))


def announce_waiting(session_key: str, event: Any, *, session_id: Optional[str] = None) -> None:  # fork: werkbank-chat
    """``eingereiht`` for a plugin message that waits before the gateway takes it; the later
    ``user.message`` of the same sender's id (its turn, possibly on another event object) stays silent."""
    if not enabled():
        return
    user_message(session_key, event, "eingereiht", session_id=session_id)
    with _lock:
        _waiting_ids[(session_key, event.metadata["client_message_id"])] = None
        while len(_waiting_ids) > _WAITING_IDS_CAP:
            del _waiting_ids[next(iter(_waiting_ids))]


def _was_waiting(session_key: Optional[str], client_message_id: Any) -> bool:  # fork: werkbank-chat
    """Whether the id was announced while waiting; forgets it."""
    if not client_message_id:
        return False
    with _lock:
        key = (session_key, client_message_id)
        return _waiting_ids.pop(key, _TAKEN_KEY) is None


def user_dropped(session_key: str, client_message_id: Optional[str], plugin_id: str, reason: str, *,
                 session_id: Optional[str] = None, notice_id: Optional[str] = None) -> None:  # fork: werkbank-chat (WB-1801)
    """``user.dropped``: an accepted plugin message that will never run; its id may be sent again. A notice
    (WB-1845) is named in ``notice_id`` alone: under ``id`` a chat would draw it as the owner's message."""
    _was_waiting(session_key, client_message_id)
    emit(session_key, session_id, None, "user.dropped", client_message_id, None,
         {"client_message_id": client_message_id, "reason": reason,
          **({"notice_id": notice_id} if notice_id else {})}, origin=plugin_id)


def user_message(session_key: Optional[str], event: Any, delivery: str, *, session_id: Optional[str] = None,
                 source_event: Any = None, merged_into: Any = None, interrupt: bool = False) -> None:
    """``user.message`` for an admitted (``turn``), steered (``nachgeschoben``) or queued (``eingereiht``) message.

    Exactly once per message: the event (and *source_event*, the command it was built from, e.g.
    ``/queue …``) is marked, later calls for it are no-ops. *source_event* supplies sender ids and
    origin when *event* is a re-built copy; *merged_into* is the pending head *event* was folded
    into; *interrupt* marks a message delivered by interrupting the running turn.
    """
    _mark_taken(event, source_event)  # fork: werkbank-chat (WB-1801)
    if not session_key or not enabled():
        return
    try:
        if any(getattr(e, _ANNOUNCED_ATTR, False) for e in (event, source_event) if e is not None):
            return
        for e in (event, source_event):
            if e is not None:
                try:
                    setattr(e, _ANNOUNCED_ATTR, True)
                except Exception:
                    pass
        sender = source_event if source_event is not None else event
        meta = getattr(sender, "metadata", None) or {}
        text = getattr(event, "text", None) or ""
        if delivery == "nachgeschoben" and str(text).lstrip().startswith("/steer"):
            text = event.get_command_args()
        client_message_id = meta.get("client_message_id")
        if meta.get("hermes_plugin_injection") is True and _was_waiting(session_key, client_message_id):
            return  # fork: werkbank-chat (WB-1801) — announced when it began to wait
        message_id = getattr(sender, "message_id", None)
        if message_id is None:
            message_id = getattr(event, "message_id", None)
        payload = {
            "delivery": delivery, "text": str(text),
            "client_message_id": client_message_id,
            "message_id": None if message_id is None else str(message_id),
            "internal": bool(getattr(event, "internal", False)),
            "media_count": len(getattr(event, "media_urls", None) or []),
        }
        head = _message_ref(merged_into) if merged_into is not None and merged_into is not event else None
        if head is not None:
            payload["merged_into"] = head
        if interrupt:
            payload["interrupt"] = True
        synthetic = getattr(event, _SYNTHETIC_ATTR, None)  # fork: werkbank-chat
        if synthetic:  # fork: werkbank-chat
            payload["synthetic"] = synthetic  # fork: werkbank-chat
        from gateway.run_plugin_injection import injecting_plugin  # fork: werkbank-chat (WB-1182)
        injected_by = injecting_plugin(sender)  # fork: werkbank-chat
        if injected_by:  # fork: werkbank-chat — the plugin's own words, never the owner's
            payload["injected_by"] = injected_by  # fork: werkbank-chat
        emit(session_key, session_id or meta.get("gateway_session_id"), _source_platform(getattr(sender, "source", None)),
             "user.message", client_message_id or message_id, None, payload, origin=event_origin(sender))
    except Exception:
        logger.debug("user.message emit failed", exc_info=True)


def folded_part(event: Any, text: str) -> dict:  # fork: werkbank-chat (WB-1175)
    """The part a message folded into the running turn contributes to its row
    (``agent.folded_messages``): the id its ``user.message`` is announced under and the sender's
    own words; an internal gateway event (no sender id, not a synthetic turn) only as a marker."""
    from gateway.run_plugin_injection import client_message_metadata
    sender = client_message_metadata(event)
    synthetic = getattr(event, _SYNTHETIC_ATTR, None)
    ref = _message_ref(event)
    if getattr(event, "internal", False) and not sender and not synthetic:
        return {"ref": ref, "internal": True}
    part = {"ref": ref, "text": str(text), **sender}
    if synthetic:
        part["synthetic"] = synthetic
    return part


def queued_into_slot(session_key: Optional[str], event: Any, head: Any, slot: Any) -> None:
    """``eingereiht`` after *event* was written into an adapter's pending slot that held *head* before.

    ``merged_into`` is set when the slot still holds *head* (the event was folded into it)."""
    _mark_taken(event)  # fork: werkbank-chat (WB-1801)
    if not session_key or not enabled():
        return
    try:
        merged = head is not None and head is not event and isinstance(slot, dict) and slot.get(session_key) is head
    except Exception:
        merged = False
    user_message(session_key, event, "eingereiht", merged_into=head if merged else None)


@dataclass
class TurnScope:
    session_key: str
    session_id: Optional[str]
    platform: Optional[str]
    turn_id: str
    tool_names: Dict[str, str] = field(default_factory=dict)
    agent: Any = None  # WB-1309: the wired turn agent (provider, compressor); dropped at the turn end

    def emit(self, type_: str, id_: Optional[str] = None, parent_id: Optional[str] = None,
             payload: Optional[Dict[str, Any]] = None) -> None:
        emit(self.session_key, self.session_id, self.platform, type_, id_, parent_id, payload)


def begin_turn(ctx: Any) -> Optional[TurnScope]:
    """``turn.start`` for a gateway turn (``TurnContext``); ``None`` when nobody listens."""
    session_key = getattr(ctx, "session_key", None)
    if not session_key or not enabled():
        return None
    scope = TurnScope(session_key=session_key, session_id=getattr(ctx, "session_id", None),
                      platform=_source_platform(getattr(ctx, "source", None)), turn_id=f"turn_{uuid.uuid4().hex}")
    inbound = getattr(ctx, "inbound_message_id", None)
    scope.emit("turn.start", scope.turn_id, None, {
        "message_id": None if inbound is None else str(inbound),
        "run_generation": getattr(ctx, "run_generation", None),
    })
    return scope


def _answer_row(messages: Any, history_offset: Any = None) -> Dict[str, Any]:
    """``{message_uid, row_id}`` of the SessionDB row holding this turn's final answer: the
    trailing assistant message without tool calls (after the turn's last user/tool row), once persisted
    (``hermes_state_messages._insert_message_rows`` stamps both on the live dict). Only the messages
    this turn added count (``history_offset``, the gateway's ``len(agent_history)``; ``0`` after a
    compression rebuilt the list). ``{}`` when the turn wrote no such message, it is not persisted
    yet or it has no visible text — never an earlier turn's row."""
    if not isinstance(messages, list):
        return {}
    if isinstance(history_offset, int) and not isinstance(history_offset, bool) and history_offset > 0:
        messages = messages[history_offset:]
    for msg in reversed(messages):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role in ("user", "tool") or msg.get("tool_calls"):
            return {}                    # the final answer comes after every tool step of its turn
        if role == "assistant":
            content = msg.get("content")
            if not (isinstance(content, str) and content.strip()):
                return {}                # an empty / non-text row never stands for the answer text
            uid, row_id = msg.get("message_uid"), msg.get("_row_id")
            ref: Dict[str, Any] = {}
            if isinstance(uid, str) and uid:
                ref["message_uid"] = uid
                if isinstance(row_id, int) and not isinstance(row_id, bool) and row_id > 0:
                    ref["row_id"] = row_id
            return ref
    return {}


def _positive(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = int(value)
    return number if number > 0 else None


def _turn_context(scope: TurnScope, res: Dict[str, Any]) -> Dict[str, Any]:
    """WB-1309: provider and context numbers of the turn, for the Werkbank chat's status line.

    ``context_tokens`` = the prompt size of the last API call (``last_prompt_tokens``, what
    ``/usage`` shows; it drops after a compression), ``context_length`` = the active model's window,
    ``compression_threshold`` = where the compressor starts. The gateway result's numbers come
    first (read from the turn's final agent), the wired agent fills the rest. Unknown or 0 is left
    out — never estimated."""
    agent, scope.agent = scope.agent, None
    comp = getattr(agent, "context_compressor", None) if agent is not None else None
    out: Dict[str, Any] = {}
    provider = getattr(agent, "provider", None) if agent is not None else None
    if isinstance(provider, str) and provider:
        out["provider"] = provider
    for name, from_res, from_comp in (("context_tokens", "last_prompt_tokens", "last_prompt_tokens"),
                                      ("context_length", "context_length", "context_length"),
                                      ("compression_threshold", None, "threshold_tokens")):
        value = _positive(res.get(from_res)) if from_res else None
        if value is None and comp is not None:
            try:
                value = _positive(getattr(comp, from_comp, None))
            except Exception:
                value = None
        if value is not None:
            out[name] = value
    return out


def end_turn(scope: Optional[TurnScope], *, result: Any = None, error: Optional[BaseException] = None) -> None:
    """Exactly one terminal event per turn: ``turn.done`` | ``turn.stopped`` | ``error``."""
    if scope is None:
        return
    try:
        if error is not None:
            scope.emit("error", scope.turn_id, None, {"stage": "turn", "error_type": type(error).__name__,
                                                     "message": _capped(str(error), 1024)[0]})
            return
        res = result if isinstance(result, dict) else {}
        payload = {
            "final_response": _redact(res.get("final_response") or ""),
            "completed": res.get("completed"), "api_calls": res.get("api_calls", 0),
            "model": res.get("model"), "session_id": res.get("session_id") or scope.session_id,
        }
        payload.update(_turn_context(scope, res))  # WB-1309: provider + context numbers, no text
        if res.get("session_id"):
            scope.session_id = res["session_id"]
        if res.get("interrupted"):
            payload["reason"] = _capped(res.get("interrupt_message") or "", 1024)[0]
            scope.emit("turn.stopped", scope.turn_id, None, payload)
        elif res.get("failed"):
            payload["failure_reason"] = res.get("failure_reason")
            payload["message"] = _capped(res.get("error") or "", 1024)[0]
            scope.emit("error", scope.turn_id, None, payload)
        else:
            payload.update(_answer_row(res.get("messages"), res.get("history_offset")))  # no clock, no text
            scope.emit("turn.done", scope.turn_id, None, payload)
    except Exception:
        logger.debug("turn end emit failed", exc_info=True)
    finally:
        scope.agent = None  # WB-1309: never keep the agent alive past the turn, error path included


_SUBAGENT_TYPES = {"subagent.start": "subagent.start", "subagent.complete": "subagent.end"}


def wire_agent(scope: Optional[TurnScope], agent: Any) -> None:
    """Tee the agent's per-turn callbacks into the stream. Existing callbacks keep running first-class;
    a ``None`` stream/interim callback stays ``None`` (setting one would switch the agent into
    streaming mode and change delivery)."""
    if scope is None or agent is None:
        return
    scope.agent = agent  # WB-1309: the turn end reads provider + compressor numbers from it

    def tee(name: str, observer: Callable[..., None], *, keep_none: bool = False) -> None:
        original = getattr(agent, name, None)
        if original is None and keep_none:
            return

        def wrapped(*args, **kwargs):
            try:
                observer(*args, **kwargs)
            except Exception:
                logger.debug("session event observer failed (%s)", name, exc_info=True)
            if original is not None:
                return original(*args, **kwargs)
            return None

        wrapped.__wrapped__ = original  # type: ignore[attr-defined]
        setattr(agent, name, wrapped)

    def on_tool_start(call_id, tool_name, args=None, *_a, **_k):
        call = str(call_id or "")
        scope.tool_names[call] = str(tool_name or "")
        text, truncated = _capped(args or {})
        scope.emit("tool.start", call, scope.turn_id, {"tool_name": str(tool_name or ""), "args": text,
                                                       "truncated": truncated})

    def on_tool_complete(call_id, tool_name, args=None, result=None, *_a, **_k):
        call = str(call_id or "")
        scope.tool_names.pop(call, None)
        text, truncated = _capped(result)
        is_error = False
        try:
            from agent.display import _detect_tool_failure
            is_error = bool(_detect_tool_failure(str(tool_name or ""), result)[0])
        except Exception:
            pass
        scope.emit("tool.end", call, scope.turn_id, {"tool_name": str(tool_name or ""), "output": text,
                                                     "truncated": truncated, "is_error": is_error})

    def on_progress(event_type, tool_name=None, preview=None, args=None, **kwargs):
        if event_type in _SUBAGENT_TYPES or event_type.startswith("subagent"):
            sub_id = kwargs.get("subagent_id")
            payload = {k: kwargs.get(k) for k in ("goal", "status", "depth", "model", "provider", "child_session_id",
                                                  "delegation_id", "tool_count", "duration_seconds")
                       if kwargs.get(k) is not None}
            if event_type not in _SUBAGENT_TYPES:
                payload["kind"] = event_type.replace("subagent_", "subagent.").split(".", 1)[-1]
                if tool_name:
                    payload["tool_name"] = str(tool_name)
            if preview:
                payload["preview"] = _capped(preview, 1024)[0]
            scope.emit(_SUBAGENT_TYPES.get(event_type, "subagent.progress"),
                       None if sub_id is None else str(sub_id),
                       str(kwargs.get("parent_id") or scope.turn_id), payload)
        elif event_type == "tool.output_risk":
            call = kwargs.get("tool_call_id")
            risk = kwargs.get("risk_metadata") or {}
            scope.emit("tool.progress", None if call is None else str(call), scope.turn_id,
                       {"kind": "output_risk", "tool_name": str(tool_name or ""), "risk": risk.get("risk")})

    def on_delta(text=None, *_a, **_k):
        if isinstance(text, str) and text:
            scope.emit("text.delta", None, scope.turn_id, {"text": text})

    def on_interim(text, *_a, already_streamed: bool = False, **_k):
        scope.emit("text.interim", None, scope.turn_id, {"text": str(text or ""),
                                                         "already_streamed": bool(already_streamed)})

    def on_status(event_type, message=None, *_a, **_k):
        scope.emit("status", None, scope.turn_id, {"kind": str(event_type), "message": _capped(message or "", 1024)[0]})

    tee("tool_start_callback", on_tool_start)
    tee("tool_complete_callback", on_tool_complete)
    tee("tool_progress_callback", on_progress)
    tee("stream_delta_callback", on_delta, keep_none=True)
    tee("interim_assistant_callback", on_interim, keep_none=True)
    tee("status_callback", on_status)


def is_delegated_child() -> bool:
    try:
        from agent.delegation_context import is_delegated_child_context
        return is_delegated_child_context()
    except Exception:
        return False


# ---------------------------------------------------------------------------------------------------
# Upstream: authority-local subscription ordering over the existing bounded transports/replay.
# Upstream added a module of the same name holding only this class; the fork's plugin event stream
# above (``on_gateway_session_event``) and the class share the module (merge WB-1801).
# ---------------------------------------------------------------------------------------------------


class SessionEvents:
    def __init__(self):
        self.lock = threading.RLock()
        self.fanout = FanoutTransport()
        # A private lifetime key prevents two profiles (or legacy TUI owners)
        # with the same persisted ID from reading each other's replay.
        self._key = uuid.uuid4().hex
        # Nothing but this object can name the key, so its ring and counters go when it does (a
        # retired or replaced LiveSession), instead of waiting for the shared cache's FIFO cap.
        weakref.finalize(self, event_replay.release_key, self._key, blocking=False).atexit = False
        self.epoch = uuid.uuid4().hex
        self.sequence = 0
        self._public_id = None
        self.execution = {}
        # Synchronous same-thread recipients (API run projections): unlike fanout peers they
        # cannot lose a frame to a detach that races the writer thread.
        self.observers = set()
        # Set by the authority that attaches transports: retires the subscription of a
        # peer whose bounded backlog overflowed, so it cannot linger looking subscribed.
        self.on_overflow = None
        # The running execution's open tool calls and its last frame time; a hosted room's info
        # poll reports them so the room shows which tool a member is in (``progress_for``).
        self._progress = None

    def note_progress(self, generation, event_type, payload):
        """Record one execution frame (the caller holds ``lock`` and passed the generation fence)."""
        progress = self._progress
        if progress is None or progress['generation'] != generation:
            progress = self._progress = {'generation': generation, 'tools': {}}
        payload = payload if isinstance(payload, dict) else {}
        tool_id = str(payload.get('tool_id') or '')
        if event_type == 'tool.start':
            progress['tools'][tool_id] = str(payload.get('name') or '') or 'tool'
        elif event_type == 'tool.complete':
            progress['tools'].pop(tool_id, None)
        progress['at'] = time.time()

    def progress_for(self, generation):
        """``{"tool", "progress_at"}`` for *generation*'s execution: the newest open tool call
        (absent between tools) and its last frame time; ``{}`` before its first frame."""
        with self.lock:
            progress = self._progress
            if progress is None or progress['generation'] != generation:
                return {}
            tools = list(progress['tools'].values())
            return {'progress_at': progress['at'], **({'tool': tools[-1]} if tools else {})}

    def release(self):
        """The session ended with no viewer left (it may stay resumable): free its replay frames
        now. A later publish or attach finds them gone and starts a new epoch, as after eviction."""
        with self.lock:
            event_replay.release_key(self._key)

    def watermark(self):
        with self.lock:
            if self.sequence and not event_replay.latest_seq(self._key):
                # The shared bounded cache evicted this session. Never reuse a
                # sequence in the old epoch, even if publication resumes later.
                self.epoch = uuid.uuid4().hex
                self.sequence = 0
            return self.epoch, self.sequence

    def publish(self, session_id, payload, *, event_type="message.complete", execution=None):
        # ``execution`` stamps this frame alone; the shared stamp is read without the lock elsewhere.
        with self.lock:
            self.watermark()
            frame = {'jsonrpc': '2.0', 'method': 'event', 'params': {
                **(self.execution if execution is None else execution), 'type': event_type, 'session_id': self._key,
                'payload': deepcopy(payload), 'replay_epoch': self.epoch}}
            event_replay._stamp_event(frame)
            if frame['params']['seq'] <= self.sequence:
                # Another publisher may evict us after watermark's lookup.
                self.epoch = uuid.uuid4().hex
                frame['params']['replay_epoch'] = self.epoch
            # The ring froze the frame under its private lookup key; live recipients see the
            # canonical ID here and ``since`` restores it on the thawed replay copies.
            frame['params']['session_id'] = session_id
            self._public_id = session_id
            self.sequence = frame['params']['seq']

            def overflow(transport):
                # The peer's socket is healthy; only its event subscription ended. Same
                # shape as the client's own synthetic gap so one consumer handles both.
                if self.on_overflow is not None:
                    self.on_overflow(transport)
                return {'jsonrpc': '2.0', 'method': 'event', 'params': {
                    'type': 'session.replay_gap', 'session_id': session_id,
                    'payload': {'replay_epoch': self.epoch, 'latest_seq': self.sequence}}}
            delivered = self.fanout.write(frame, overflow=overflow)
            for observer in tuple(self.observers):
                try:
                    observer(frame)
                    delivered = True
                except Exception:
                    # A request-owned projection cannot undo committed publication or starve peers.
                    logging.getLogger(__name__).warning('Session event observer failed for %s', session_id,
                                                        exc_info=True)
            # True when a live viewer or observer took the frame; the replay ring alone is not
            # delivery (a detached finite viewer reads nothing until it reattaches).
            return delivered

    def catch_up(self, transport, epoch, sequence):
        """Caller holds ``lock``, before *transport* joins ``fanout``: write it the frames after the
        cursor its connection's replay answered. A reconnect asks ``session.events.since`` and then
        ``session.resume``; whatever the session published in between went to no live peer of this
        socket, and the replay was already over, so a reply's tail and ``message.complete`` were lost
        and the view stayed on its first chunk. Under the lock nothing can publish ahead of them."""
        replay = self.since(epoch, sequence)
        if replay['snapshot_required']:
            return
        for frame in replay['events']:
            transport.write({'jsonrpc': '2.0', 'method': 'event', 'params': frame})

    def since(self, epoch, sequence):
        with self.lock:
            current_epoch, latest = self.watermark()
            frames = event_replay.events_since(self._key, sequence)
            missing = (epoch != current_epoch or sequence > latest
                       or event_replay.is_truncated(self._key, sequence)
                       or event_replay.latest_seq(self._key) != latest)
            events = [] if missing else [
                {**frame, 'session_id': self._public_id} if frame.get('session_id') == self._key else frame
                for frame in frames]
            return {'events': events, 'latest_seq': latest, 'last_sequence': latest,
                    'epoch': current_epoch, 'replay_epoch': current_epoch,
                    'truncated': missing, 'snapshot_required': missing, 'count': len(events)}
