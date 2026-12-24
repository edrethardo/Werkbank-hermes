"""Plugin-triggered gateway turns (``PluginContext.inject_message``): the process-wide injector this
runner publishes, the thread-safe scheduler, and the dispatch through the adapter message path.

Two targets: an existing session (``session_key``; route and session id pinned from the store) or a
messaging chat (``origin``) whose session is created — or continued — through the normal session path
in the calling plugin's OWN profile. The origin path never chooses a profile: the gateway's routing
for that chat through that profile's adapter must already land in the plugin's profile, so a human
follow-up in the same chat keys into the same session."""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import contextvars
import itertools
import logging
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

from gateway.config import Platform
from gateway.delivery import prime_revived_egress
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource

logger = logging.getLogger("gateway.run")

# First element of the identity a plugin's FIFO admission carries (``_admit_plugin_injection``).
_PLUGIN_PRODUCER = "plugin"
# fork: werkbank-chat (WB-1801) — ``_run_in_process_plugin_turn``: re-check of a busy lane (the drain's own
# classic-slot retry interval), and of a started turn's claim of the running slot; how long that start may take.
_LANE_RETRY_S, _SLOT_POLL_S, _START_LIMIT_S = 0.25, 0.02, 120.0
# fork: WB-1845 — starts of a message nobody can send again (no client id), and the pause between two; how
# long it may wait at the session cap, where it holds back the chat's later plugin messages
_START_ATTEMPTS, _START_RETRY_S, _CAP_WAIT_LIMIT_S = 3, 2.0, 60.0
_ACCEPTED_SEQ = itertools.count()


@dataclass(eq=False)
class _AcceptedMessage:  # fork: werkbank-chat (WB-1801)
    """A keyed plugin message the plugin was told ``True`` for and that neither the session's durable FIFO
    nor a turn holds yet. It stays in ``GatewayRunner._accepted_plugin_messages`` until exactly one of them
    takes it, it is spooled for the next start, or it is dropped (with a ``user.dropped`` event). Apart
    from the registration only the gateway loop touches it."""
    seq: int
    session_key: str
    content: str
    plugin_id: str
    client_message_id: Optional[str] = None
    media_urls: Optional[list] = None
    media_types: Optional[list] = None
    notice_id: Optional[str] = None  # WB-1845: the plugin's own notice, named when it is dropped
    source: Any = None
    handing_over: bool = False  # an admission or an adapter start is in flight: its outcome decides
    reset: bool = False         # /new came during that hand-over
    announced: bool = False
    drop_reason: str = "not_routed"
    keep: bool = False          # WB-1845: given up, and without any id no drop could name it: spooled


def _plugin_admission(row) -> bool:
    import json
    request_id, identity = row.get("request_id"), None
    if (isinstance(request_id, str) and request_id.startswith("[")
            and str(row.get("principal_id")).startswith("automation:")):
        with contextlib.suppress(ValueError):
            identity = json.loads(request_id)
    return isinstance(identity, list) and identity[:1] == [_PLUGIN_PRODUCER]


def admission_turn_scope(authority, ref, live, row):
    """The scope one claimed FIFO admission executes in. A plugin's message waits for the session's
    running background review and plugin forks instead of superseding them
    (:func:`agent.background_review.turn_waits_for_background_work`); every other admission, a
    person's above all, runs unscoped and supersedes them at once. A person's input queued behind
    the plugin's message (already, or arriving while it waits) or steered or redirected into it
    (:func:`wake_background_wait`) and a gateway drain or profile retirement end that wait at once,
    so neither inherits it."""
    if not _plugin_admission(row):
        return contextlib.nullcontext()
    return _waiting_turn(authority, ref, live)


@contextlib.contextmanager
def _waiting_turn(authority, ref, live):
    import threading
    from agent.background_review import turn_waits_for_background_work
    live.background_wait = person_queued = threading.Event()
    wake_background_wait(authority, ref)  # input committed before the claim stamped this wait

    def ends_wait():
        return person_queued.is_set() or authority.runner._draining or authority.retiring
    try:
        with turn_waits_for_background_work(ends_wait):
            yield
    finally:
        if live.background_wait is person_queued:
            live.background_wait = None


def wake_background_wait(authority, ref, *, person_input=False):
    """A plugin turn of *ref* waiting for background work stops waiting once a person's input is
    queued behind it (from ``SessionAuthority._schedule``, every admission's arrival signal) or,
    with ``person_input``, has landed inside the running turn (:func:`person_input_joined_turn`)."""
    live = authority.sessions.get(ref.session_id)
    wait = getattr(live, "background_wait", None)
    if wait is None or wait.is_set():
        return
    if person_input:
        wait.set()
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _wake_if_person_queued(authority, ref, wait)
        return
    # On the gateway loop (``_schedule``, the drain stamping the wait): the ledger read runs in a
    # worker, never on the loop; the waiting turn polls the event, so a late set still ends it.
    loop.run_in_executor(None, contextvars.copy_context().run, _wake_if_person_queued, authority, ref,
                         wait).add_done_callback(_log_wake_failure)


def _wake_if_person_queued(authority, ref, wait):
    from gateway.session_unattended_unknown import is_unattended
    from hermes_state_runtime import list_session_admissions
    if any(row["status"] == "queued" and not is_unattended(row)
           for row in list_session_admissions(authority.db, session_id=ref.session_id)):
        wait.set()


def _log_wake_failure(future):
    if not future.cancelled() and future.exception() is not None:
        logger.warning("Plugin turn background-wait check failed", exc_info=future.exception())


def person_input_joined_turn(runner, session_key):
    """From ``_fold_into_running_turn`` (every accepted steer and active-turn redirect, whichever
    path accepted it): the person's text went into the running turn and is never queued, so no
    arrival signal reports it."""
    from gateway.session_authorities import active_authority
    authority = active_authority(runner)
    # Every steer, /stop and /new lands here on the loop: with no plugin turn waiting (the common
    # case) nothing touches SessionDB; the owner lookup otherwise runs in a worker, never on the loop.
    if authority is None or not any(_wait_pending(live) for live in list(authority.sessions.values())):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _wake_joined_turn(runner, authority, session_key)
        return
    loop.run_in_executor(None, contextvars.copy_context().run, _wake_joined_turn, runner, authority,
                         session_key).add_done_callback(_log_wake_failure)


def _wait_pending(live):
    wait = getattr(live, "background_wait", None)
    return wait is not None and not wait.is_set()


def _wake_joined_turn(runner, authority, session_key):
    from gateway.session_contract import SessionRef
    session_id = runner.session_store.peek_session_id(session_key)
    if session_id:
        wake_background_wait(authority, SessionRef(authority.profile_id, authority.logical_owner(session_id)),
                             person_input=True)


def _client_message_id_meta(client_message_id: Optional[str]) -> dict:  # fork: werkbank-chat
    """Metadata entry for a sender-chosen message id (absent when none was given)."""
    return {"client_message_id": client_message_id} if client_message_id else {}  # fork: werkbank-chat


NOTICE_KEY = "hermes_notice_id"  # fork: WB-1845 — in the event metadata


def _notice_meta(notice_id: Optional[str]) -> dict:  # fork: WB-1845
    return {NOTICE_KEY: notice_id} if notice_id else {}


def board_notice_id(event: Any) -> Optional[str]:  # fork: WB-1845
    """The id of the plugin notice *event* carries (``inject_message(notice_id=…)``), else ``None``.

    A notice may hold another agent's text, framed as data by the plugin: whatever would act on its words
    or load what they name (``@`` references) must leave it exactly as it is."""
    notice_id = (getattr(event, "metadata", None) or {}).get(NOTICE_KEY)
    return notice_id if injecting_plugin(event) and isinstance(notice_id, str) and notice_id else None


def injecting_plugin(event: Any) -> Optional[str]:  # fork: werkbank-chat (WB-1182)
    """The id of the plugin that injected *event* (``PluginContext.inject_message``), else ``None``.

    Only an internal event flagged by the injector itself qualifies — a human message never does."""
    meta = getattr(event, "metadata", None) or {}  # fork: werkbank-chat
    if not getattr(event, "internal", False) or meta.get("hermes_plugin_injection") is not True:  # fork: werkbank-chat
        return None  # fork: werkbank-chat
    plugin_id = meta.get("hermes_plugin_id")  # fork: werkbank-chat
    return plugin_id if isinstance(plugin_id, str) and plugin_id else None  # fork: werkbank-chat


def _with_media(event: MessageEvent, media_urls: Optional[list], media_types: Optional[list]) -> MessageEvent:  # fork: werkbank-chat
    """Plugin attachments (validated by ``plugins_injection``) on *event*: all images → a PHOTO event,
    else DOCUMENT; ``media_text_inlined`` False — the content is not in the text, the agent reads the
    cached file (the document note says so). Without media the text event stays as it is."""
    if media_urls:  # fork: werkbank-chat
        types = list(media_types or [])  # fork: werkbank-chat
        event.message_type = (MessageType.PHOTO if all(t.startswith("image/") for t in types)  # fork: werkbank-chat
                              else MessageType.DOCUMENT)  # fork: werkbank-chat
        event.media_urls, event.media_types = list(media_urls), types  # fork: werkbank-chat
        event.media_text_inlined = [False] * len(media_urls)  # fork: werkbank-chat
    return event  # fork: werkbank-chat


def client_message_metadata(event: Any) -> dict:  # fork: werkbank-chat
    """``{"client_message_id": …, "hermes_plugin_id": …}`` for a plugin-injected event, each key
    only when known; ``{}`` for anything else.

    Merged into ``persist_user_display_metadata`` so the turn's SessionDB user row names its
    message and the plugin that sent it exactly. Only internal plugin injections qualify: a human
    message never does, and ``message_id`` (reply anchor, ledger key) is never touched. An
    injection WITHOUT a client id (a Werkbank wake order) still names its plugin (WB-1182), so a
    surface can show it as a system line instead of the owner's words — or not at all."""
    meta = getattr(event, "metadata", None) or {}  # fork: werkbank-chat
    if not getattr(event, "internal", False) or meta.get("hermes_plugin_injection") is not True:  # fork: werkbank-chat
        return {}  # fork: werkbank-chat
    cmid = meta.get("client_message_id")  # fork: werkbank-chat
    plugin_id = injecting_plugin(event)  # fork: werkbank-chat
    return {**({"client_message_id": cmid} if isinstance(cmid, str) and cmid else {}),  # fork: werkbank-chat
            **({"hermes_plugin_id": plugin_id} if plugin_id else {})}  # fork: werkbank-chat


def _session_key_profile(session_key: str) -> Optional[str]:  # fork: werkbank-chat
    """Profile named by a gateway key's ``agent:<ns>`` slot, ``None`` for a non-gateway key."""
    parts = session_key.split(":")  # fork: werkbank-chat
    if len(parts) < 3 or parts[0] != "agent" or not parts[1]:  # fork: werkbank-chat
        return None  # fork: werkbank-chat
    from gateway.session import profile_from_session_key_namespace  # fork: werkbank-chat
    return profile_from_session_key_namespace(parts[1])  # fork: werkbank-chat


class GatewayPluginInjectionMixin:
    def _install_plugin_message_injector(self) -> None:
        """Publish this live gateway's plugin message scheduler process-wide. Runs on the gateway
        loop at startup: its context is the one every plugin-triggered turn starts from."""
        from hermes_cli.plugins import publish_gateway_message_host

        self._plugin_injection_context = contextvars.copy_context()
        publish_gateway_message_host(self, self._schedule_plugin_message_injection)

    def _clear_plugin_message_injector(self) -> None:
        """Remove this runner's scheduler without clobbering a newer owner."""
        from hermes_cli.plugins import clear_published_gateway_message_host

        clear_published_gateway_message_host(self)

    def _schedule_plugin_message_injection(
        self, *, content: str, plugin_id: str, session_key: Optional[str] = None,
        origin: Optional[Mapping[str, Any]] = None, plugin_home: Optional[Path] = None,
        client_message_id: Optional[str] = None,  # fork: werkbank-chat
        reply_to_message_id: Optional[str] = None,  # fork: werkbank-chat
        media_urls: Optional[list] = None, media_types: Optional[list] = None,  # fork: werkbank-chat
        as_command: bool = False,  # fork: werkbank-chat (WB-1256)
        notice_id: Optional[str] = None,  # fork: WB-1845 — ``session_key`` only
        keyless: bool = False, calling_session_key: str = "",
    ) -> bool:
        """Schedule a plugin-triggered turn on the live gateway loop (thread-safe).

        With ``origin`` the profile, origin and adapter checks run here, synchronously, so the plugin
        gets ``False`` for a chat it may not start; authorization is rechecked at dispatch. ``keyless``
        (neither given) picks the target here too (``gateway/plugin_keyless_inject.py``)."""
        from gateway.run import safe_schedule_threadsafe
        loop = getattr(self, "_gateway_loop", None)
        if not getattr(self, "_running", False) or loop is None or loop.is_closed():
            return False

        if keyless:
            from gateway import plugin_keyless_inject
            resolved = plugin_keyless_inject.resolve(self, plugin_home=plugin_home, plugin_id=plugin_id,
                                                     calling_session_key=calling_session_key)
            if resolved is None:
                return False
            target = f"session={resolved[1].route} (no key given)"
            coro = plugin_keyless_inject.admit(self, *resolved, content=content, plugin_id=plugin_id)
        elif origin is not None:
            source = self._plugin_origin_source(origin, plugin_home=plugin_home, plugin_id=plugin_id)
            if source is None or not self._plugin_origin_admissible(source, plugin_home=plugin_home,
                                                                    plugin_id=plugin_id):
                return False
            target = f"origin={source.platform.value}/{source.chat_id}"
            coro = self._dispatch_plugin_origin_injection(source=source, content=content, plugin_id=plugin_id,
                                                          client_message_id=client_message_id,  # fork: werkbank-chat
                                                          reply_to_message_id=reply_to_message_id,  # fork: werkbank-chat
                                                          media_urls=media_urls, media_types=media_types)  # fork: werkbank-chat
        else:
            if as_command and (media_urls or media_types):  # fork: werkbank-chat (WB-1256)
                return False  # fork: werkbank-chat — a command carries no attachments
            if not self._plugin_session_key_admissible(session_key, plugin_home=plugin_home, plugin_id=plugin_id):
                return False
            # fork: werkbank-chat (WB-1127 review) — a key this gateway does not know yet must still name
            # the plugin's own profile; upstream leaves it to dispatch, the plugin learns it at once.
            if (not isinstance(session_key, str)
                    or (self.session_store.lookup_by_session_key(session_key) is None
                        and not self._plugin_session_in_own_profile(
                            session_key, plugin_home=plugin_home, plugin_id=plugin_id,
                            what="Plugin message injection"))):
                return False
            target = f"session={session_key}"
            accepted = None if as_command else self._accept_plugin_message(  # fork: werkbank-chat (WB-1801)
                session_key, content=content, plugin_id=plugin_id, client_message_id=client_message_id,
                media_urls=media_urls, media_types=media_types, notice_id=notice_id)
            coro = self._dispatch_plugin_message_injection(
                session_key=session_key, content=content, plugin_id=plugin_id, plugin_home=plugin_home,
                **({"notice_id": notice_id} if notice_id else {}),  # fork: WB-1845
                client_message_id=client_message_id,  # fork: werkbank-chat
                reply_to_message_id=reply_to_message_id,  # fork: werkbank-chat
                media_urls=media_urls, media_types=media_types,  # fork: werkbank-chat
                as_command=as_command,  # fork: werkbank-chat (WB-1256)
                accepted=accepted,  # fork: werkbank-chat (WB-1801)
            )
            if not self._submit_plugin_coroutine(coro, loop, plugin_id=plugin_id, target=target,  # fork: werkbank-chat
                                                 what="Plugin message injection"):  # fork: werkbank-chat
                self._settle_accepted(accepted)  # fork: werkbank-chat — the plugin learns ``False``
                return False
            return True
        return self._submit_plugin_coroutine(coro, loop, plugin_id=plugin_id, target=target,  # fork: werkbank-chat
                                             what="Plugin message injection")  # fork: werkbank-chat

    def _submit_plugin_coroutine(  # fork: werkbank-chat
        self, coro, loop, *, plugin_id: str, target: str, what: str,
    ) -> bool:
        """Run *coro* on the gateway loop from any thread; log a falsy or failed result."""
        from gateway.run import safe_schedule_threadsafe
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        # The dispatch, the FIFO drain it may start and every turn that drain runs begin from the
        # gateway's own context, never the caller's: called from a plugin's session fork (its tool
        # handler) or from inside a turn, the caller's context carries the fork's turn origin and
        # that turn's scopes, which the injected turn would otherwise inherit.
        context = getattr(self, "_plugin_injection_context", None)
        context = contextvars.Context() if context is None else context.copy()
        if current_loop is loop:
            try:
                future = loop.create_task(coro, context=context)
            except Exception:
                coro.close()
                logger.warning("%s scheduling failed", what, exc_info=True)  # fork: werkbank-chat
                return False
            self._background_tasks.add(future)
            future.add_done_callback(self._background_tasks.discard)
        else:
            # The loop runs the scheduling callback, and so the task, in the context it was
            # submitted from.
            future = context.run(
                safe_schedule_threadsafe, coro, loop, logger=logger,
                log_message=f"{what} scheduling failed", log_level=logging.WARNING,  # fork: werkbank-chat
            )
            if future is None:
                return False

        def _log_result(completed) -> None:
            try:
                if completed.result():
                    return
            except (asyncio.CancelledError, concurrent.futures.CancelledError):
                return
            except Exception:  # dispatch boundary: the plugin already got True; log, never raise
                logger.warning("%s failed: plugin=%s %s", what, plugin_id, target, exc_info=True)  # fork: werkbank-chat
                return
            logger.warning("%s was not routed: plugin=%s %s", what, plugin_id, target)  # fork: werkbank-chat

        future.add_done_callback(_log_result)
        return True

    def _plugin_injection_accepting(self) -> bool:
        return getattr(self, "_running", False) and not getattr(self, "_draining", False)

    def _plugin_injection_scope(self, source: SessionSource, home: Optional[Path] = None):
        """Multiplex: enter the source's profile runtime scope (or *home*'s, when the owner is known)
        around ``handle_message`` so the background task it spawns — the turn AND the reply send after
        the handler returns — inherits that profile's home and secrets (this coroutine runs from the
        default loop context, not from the profile adapter's own intake task)."""
        if getattr(getattr(self, "config", None), "multiplex_profiles", False) is not True:
            return contextlib.nullcontext()
        from gateway.run import _async_profile_runtime_scope
        return _async_profile_runtime_scope(home or self._resolve_profile_home_for_source(source))

    def _plugin_injection_authorized(self, source: SessionSource, *, plugin_id: str, target: str) -> bool:
        """Current gateway authorization for the route the injected turn will run as. Host-side
        plugin code is trusted to ask, never to widen access: a stored or supplied route must pass
        today's allowlists / pairing / allow-all, and adapter-time grants (Discord roles) do not count."""
        try:
            authorized = self._is_user_authorized_for_source(source, allow_adapter_delegation=False)
        except Exception:
            logger.warning("Plugin message injection authorization check failed: plugin=%s %s",
                           plugin_id, target, exc_info=True)
            return False
        if not authorized:
            logger.warning("Plugin message injection denied by current gateway authorization: plugin=%s %s",
                           plugin_id, target)
        return authorized

    def _plugin_session_key_admissible(self, session_key: str, *, plugin_home: Optional[Path], plugin_id: str) -> bool:
        """Synchronous refusal of a keyed injection into another profile's session (local or
        messaging), so the plugin gets ``False``; an unknown key is decided at dispatch, as before.
        Dispatch rechecks."""
        entry = self.session_store.lookup_by_session_key(session_key)
        if entry is None or entry.origin is None:
            return True
        from gateway.session_identity import replace_source
        source = replace_source(self._restored_source(entry))
        if source.platform == Platform.LOCAL:
            return self._plugin_local_session(source, session_key, plugin_home=plugin_home,
                                              plugin_id=plugin_id) is not None
        return self._plugin_messaging_session_owned(session_key, plugin_home=plugin_home, plugin_id=plugin_id)

    def _plugin_messaging_session_owned(self, session_key: str, *, plugin_home: Optional[Path],
                                        plugin_id: str) -> bool:
        """A messaging session belongs to the profile its key names (``agent:<profile>:...``) under
        multiplexing, and to the one served profile of a standalone gateway; it must be the plugin's
        own, as on the origin path. A caller with no plugin home is left to dispatch, as before."""
        if plugin_home is None:
            return True
        profile = self._served_profile_for_home(plugin_home)
        owner = profile
        if profile is not None and getattr(getattr(self, "config", None), "multiplex_profiles", False) is True:
            from hermes_state_keys import profile_from_session_key
            owner = profile_from_session_key(session_key)
        if profile is not None and owner == profile:
            return True
        logger.warning("Plugin message injection refused: plugin=%s session=%s belongs to profile %s, not the "
                       "plugin's profile %s", plugin_id, session_key, owner, profile)
        return False

    def _plugin_local_session(self, source: SessionSource, session_key: str, *, plugin_home: Optional[Path],
                              plugin_id: str):
        """A local session's own source passes no chat allowlist, so the plugin's profile boundary is
        the only check: the session authority registered for the plugin's immutable home must hold
        the live session under this key. Its ``LiveSession``, or ``None`` (logged). Never resolved
        through the source's profile, whose fallback is the ambient scope (a default-profile local
        source carries none, so under beta's scope it would read as beta's)."""
        from gateway.session_authorities import authority_for_home
        authority = authority_for_home(self, plugin_home) if plugin_home is not None else None
        live = authority.sessions.get(source.chat_id) if authority is not None else None
        if live is not None and live.route == session_key:
            return live
        logger.warning("Plugin message injection refused: plugin=%s session=%s is not a live local session of the "
                       "plugin's profile home %s", plugin_id, session_key, plugin_home)
        return None

    # ── accepted, not yet running (WB-1801) ──────────────────────────────────────  # fork: werkbank-chat

    def _accept_plugin_message(self, session_key: str, *, content: str, plugin_id: str,
                               client_message_id: Optional[str] = None, media_urls: Optional[list] = None,
                               media_types: Optional[list] = None, notice_id: Optional[str] = None,
                               **_ignored: Any) -> _AcceptedMessage:
        """Register a message before the plugin is told ``True`` for it (any thread)."""
        accepted = _AcceptedMessage(next(_ACCEPTED_SEQ), session_key, content, plugin_id, client_message_id,
                                    media_urls, media_types, notice_id)
        self.__dict__.setdefault("_accepted_plugin_messages", {})[accepted.seq] = accepted
        return accepted

    def _is_accepted(self, accepted: _AcceptedMessage) -> bool:
        return accepted.seq in self.__dict__.get("_accepted_plugin_messages", {})

    def _settle_accepted(self, accepted: Optional[_AcceptedMessage]) -> bool:
        """Take the message off the register; ``False`` when somebody else already settled it."""
        return accepted is not None and self.__dict__.get("_accepted_plugin_messages", {}).pop(
            accepted.seq, None) is not None

    def _accepted_session_id(self, accepted: _AcceptedMessage) -> Optional[str]:
        """The route's session id now: a stale one would open a new epoch at the listeners."""
        with contextlib.suppress(Exception):
            return self.session_store.peek_session_id(accepted.session_key)
        return None

    def _announce_accepted(self, accepted: _AcceptedMessage) -> None:
        """``user.message`` / ``eingereiht`` once, at the message's first wait; its start then stays silent
        (``session_events.announce_waiting``). A message without a sender's id is announced at its start."""
        if accepted.announced or not accepted.client_message_id:
            return
        accepted.announced = True
        source = accepted.source
        if source is None:
            with contextlib.suppress(Exception):
                source = self.session_store.lookup_by_session_key(accepted.session_key).origin
        from gateway import session_events
        session_events.announce_waiting(accepted.session_key, _with_media(MessageEvent(
            text=accepted.content, message_type=MessageType.TEXT, source=source, internal=True,
            metadata={"hermes_plugin_id": accepted.plugin_id, "hermes_plugin_injection": True,
                      "client_message_id": accepted.client_message_id},
        ), accepted.media_urls, accepted.media_types), session_id=self._accepted_session_id(accepted))

    def _drop_accepted(self, accepted: _AcceptedMessage, reason: str) -> bool:
        """The message will never run: tell the listeners, so the sender's id is free again."""
        if not self._settle_accepted(accepted):
            return False
        logger.warning("Plugin message injection dropped (%s): plugin=%s session=%s client_message_id=%s",
                       reason, accepted.plugin_id, accepted.session_key,
                       accepted.client_message_id or accepted.notice_id)
        from gateway import session_events
        session_events.user_dropped(accepted.session_key, accepted.client_message_id, accepted.plugin_id, reason,
                                    session_id=self._accepted_session_id(accepted), notice_id=accepted.notice_id)
        return True

    def _drop_accepted_for_reset(self, session_key: str) -> None:
        """/new: the old conversation's waiting plugin messages never run. /stop leaves them waiting."""
        for accepted in list(self.__dict__.get("_accepted_plugin_messages", {}).values()):
            if accepted.session_key != session_key:
                continue
            if accepted.handing_over:
                accepted.reset = True
            else:
                self._drop_accepted(accepted, "reset")

    def _spool_accepted(self, only: Optional[_AcceptedMessage] = None) -> int:
        """Gateway stop: the messages still waiting (or *only* that one) go to the pending-message spool the
        next start replays into the transcript (``shutdown_flush.recover_gateway_pending``), each once: it
        leaves the register before its file is written. One being handed over is left to that outcome."""
        from gateway.shutdown_flush import flush_plugin_message
        waiting = [only] if only is not None else sorted(
            self.__dict__.get("_accepted_plugin_messages", {}).values(), key=lambda item: item.seq)
        spooled = 0
        for accepted in waiting:
            if accepted.handing_over or not self._settle_accepted(accepted):
                continue
            if flush_plugin_message(
                    accepted.session_key, accepted.content, seq=accepted.seq, plugin_id=accepted.plugin_id,
                    client_message_id=accepted.client_message_id,
                    media=list(zip(accepted.media_urls or [], accepted.media_types or []))):
                spooled += 1
                logger.info("Plugin message injection kept for the next start: plugin=%s session=%s "
                            "client_message_id=%s", accepted.plugin_id, accepted.session_key,
                            accepted.client_message_id)
            else:
                self.__dict__["_accepted_plugin_messages"][accepted.seq] = accepted
                self._drop_accepted(accepted, "spool_failed")
        return spooled

    def _settle_unrouted(self, accepted: _AcceptedMessage) -> bool:
        """The dispatch gave the message up: keep it for the next start when the gateway is stopping (or
        ``keep`` says so), else drop it audibly. Always ``False``: it was not routed."""
        accepted.handing_over = False
        if accepted.reset:
            self._drop_accepted(accepted, "reset")
        elif accepted.keep or not self._plugin_injection_accepting():
            self._spool_accepted(accepted)
        else:
            self._drop_accepted(accepted, accepted.drop_reason)
        return False

    async def _dispatch_plugin_message_injection(  # fork: werkbank-chat (WB-1801)
        self, *, session_key: str, plugin_home: Optional[Path] = None, as_command: bool = False,
        accepted: Optional[_AcceptedMessage] = None, **message: Any,
    ) -> bool:
        """``_dispatch_plugin_message`` in the order the messages of one route were scheduled, also while
        one waits for the in-process lane. A command never waits: it may be the /stop of that turn."""
        if as_command:
            return await self._dispatch_plugin_message(
                session_key=session_key, plugin_home=plugin_home, as_command=True, **message)
        from functools import partial
        from gateway.session_authority import keyed_turn
        if accepted is None:
            accepted = self._accept_plugin_message(session_key, **message)
        try:
            async with keyed_turn(self.__dict__.setdefault("_plugin_message_turns", {}), session_key,
                                  queued=partial(self._announce_accepted, accepted)):
                if not self._is_accepted(accepted):
                    return False  # /new dropped it, or the stopping gateway spooled it
                if await self._dispatch_plugin_message(
                        session_key=session_key, plugin_home=plugin_home, accepted=accepted, **message):
                    self._settle_accepted(accepted)
                    return True
                return self._settle_unrouted(accepted)
        except BaseException:
            if accepted.handing_over:  # cancelled mid-commit: it may have landed, so it is never spooled too
                accepted.handing_over = False
                self._drop_accepted(accepted, "error")
            elif self._is_accepted(accepted):
                accepted.drop_reason = "error"
                self._settle_unrouted(accepted)
            raise

    async def _dispatch_plugin_message(
        self, *, session_key: str, content: str, plugin_id: str, plugin_home: Optional[Path] = None,
        client_message_id: Optional[str] = None,  # fork: werkbank-chat
        reply_to_message_id: Optional[str] = None,  # fork: werkbank-chat
        media_urls: Optional[list] = None, media_types: Optional[list] = None,  # fork: werkbank-chat
        as_command: bool = False,  # fork: werkbank-chat (WB-1256)
        notice_id: Optional[str] = None,  # fork: WB-1845
        accepted: Optional[_AcceptedMessage] = None,  # fork: werkbank-chat (WB-1801)
    ) -> bool:
        """Route a plugin-triggered turn through the session's live adapter. ``reply_to_message_id``
        becomes the turn's reply anchor (``reply_anchor_override``); ``message_id`` stays unset.
        ``as_command`` (WB-1256): the text is a slash command of the session's owner — it may control
        the gateway (``allow_gateway_control``) and takes the owner's command path; its reply and its
        pickers go to the session's event stream (``gateway/plugin_commands.py``)."""
        if not self._plugin_injection_accepting():
            return False
        entry = await self.async_session_store.lookup_by_session_key(session_key)
        if entry is None or entry.origin is None or not self._plugin_injection_accepting():
            return False

        from gateway.session_identity import replace_source
        source = replace_source(self._restored_source(entry))
        if accepted is not None:  # fork: werkbank-chat (WB-1801)
            accepted.source = source
        if source.platform == Platform.LOCAL:
            if as_command:  # fork: werkbank-chat — a local session's commands are its own client's, not a plugin's
                return False
            if accepted is not None:  # fork: werkbank-chat (WB-1801)
                if not self._is_accepted(accepted):
                    return False
                accepted.handing_over = True  # one commit, no wait: only its answer settles the message
            return await self._dispatch_plugin_local_injection(
                source, entry, content=content, plugin_id=plugin_id, plugin_home=plugin_home,
                client_message_id=client_message_id, reply_to_message_id=reply_to_message_id,  # fork: werkbank-chat
                media_urls=media_urls, media_types=media_types, notice_id=notice_id)  # fork: werkbank-chat
        if not self._plugin_messaging_session_owned(session_key, plugin_home=plugin_home, plugin_id=plugin_id):
            return False
        if not self._plugin_injection_authorized(source, plugin_id=plugin_id, target=f"session={session_key}"):
            if as_command:  # fork: werkbank-chat (WB-1256) — the board learns why nothing happened
                from gateway import plugin_commands  # fork: werkbank-chat
                plugin_commands.emit_reply(MessageEvent(  # fork: werkbank-chat
                    text=content, message_type=MessageType.TEXT, source=source, internal=True,  # fork: werkbank-chat
                    metadata={"hermes_plugin_id": plugin_id, "gateway_session_key": session_key,  # fork: werkbank-chat
                              "gateway_session_id": entry.session_id,  # fork: werkbank-chat
                              **_client_message_id_meta(client_message_id)}),  # fork: werkbank-chat
                    "Befehl abgewiesen: diese Sitzung darf keine Befehle ausführen.", refused=True)  # fork: werkbank-chat
            return False

        adapter = self._delivery_adapter_for(source)
        if adapter is None:
            return False

        event = MessageEvent(
            text=content, message_type=MessageType.TEXT, source=source, internal=True,
            allow_gateway_control=bool(as_command),  # fork: werkbank-chat (WB-1256)
            reply_anchor_override=reply_to_message_id,  # fork: werkbank-chat
            metadata={
                "hermes_plugin_id": plugin_id, "hermes_plugin_injection": True,
                "gateway_session_key": session_key, "gateway_session_id": entry.session_id,
                "gateway_session_strict": True,
                **_client_message_id_meta(client_message_id),  # fork: werkbank-chat
                **_notice_meta(notice_id),  # fork: WB-1845
                **({"hermes_plugin_command": True} if as_command else {}),  # fork: werkbank-chat (WB-1256)
            },
        )
        # Both lanes below answer through this adapter: warm a Relay's egress routing first.
        prime_revived_egress(adapter, event)
        async with self._plugin_injection_scope(source):
            if as_command:
                # A board command (WB-1256) takes the owner's command path in process, exactly as a
                # native command does under the session authority: commands never enter the FIFO
                # (``_hm_authority_admission``). Its reply and pickers go to the session's event stream.
                await adapter.handle_message(event)
            else:
                from gateway.session_authorities import active_authority  # fork: werkbank-chat (WB-1801)
                authority = active_authority(self)

                async def admit(session_id):
                    if not self._is_accepted(accepted):
                        return False  # /new dropped it, or the stopping gateway spooled it
                    accepted.handing_over = True  # a cancelled commit leaves it set: it may have landed
                    admitted = await self._admit_plugin_injection(
                        adapter, source, session_key=session_key, session_id=session_id,
                        content=content, plugin_id=plugin_id,
                        client_message_id=client_message_id, reply_to_message_id=reply_to_message_id,  # fork: werkbank-chat
                        media_urls=media_urls, media_types=media_types,  # fork: werkbank-chat
                        notice_id=notice_id,  # fork: WB-1845
                        fallback_without_envelope=True)  # fork: werkbank-chat (WB-1801)
                    accepted.handing_over = False
                    return admitted
                event = _with_media(event, media_urls, media_types)  # fork: werkbank-chat
                if authority is None:
                    if not self._is_accepted(accepted):  # fork: werkbank-chat (WB-1801)
                        return False
                    accepted.handing_over = True  # the adapter's own queue holds it
                    await adapter.handle_message(event)
                else:  # fork: werkbank-chat (WB-1801)
                    admitted = await admit(entry.session_id)
                    if admitted is None:
                        admitted = await self._run_in_process_plugin_turn(
                            authority, adapter, event, admit, accepted)
                    return admitted
        logger.info(
            "Plugin message injection dispatched: plugin=%s session=%s session_id=%s",
            plugin_id, session_key, entry.session_id,
        )
        return True

    async def _run_in_process_plugin_turn(  # fork: werkbank-chat (WB-1801)
        self, authority, adapter, event: MessageEvent, admit, accepted: _AcceptedMessage,
    ) -> bool:
        """The first plugin message of a chat with no committed human message: the FIFO has no connector
        provenance to borrow, so the turn runs in process, but never beside a FIFO turn of its route. It
        starts only while the lane is free, and until it holds the running slot no admission is claimed
        there (``SessionAuthority.in_process_starts``; from then on ``_classic_turn_holds`` parks the
        FIFO). While it waits, a human message may be admitted: then *admit* takes this one into the FIFO
        behind it. A /stop leaves it waiting, a /new drops it (``_drop_accepted_for_reset``).

        WB-1845: a failed start is told to the sender by its client id (``user.dropped``), who sends it
        again. A message without one has no such sender: it is started again here, at most
        ``_START_ATTEMPTS`` times. A start that lost the lane to somebody else does not count, and at the
        session cap it waits, at most ``_CAP_WAIT_LIMIT_S``, instead of being refused. Given up, a board
        notice is dropped by its ``notice_id`` (the board opens its request again), a line without any id is
        kept for the next gateway start; never both."""
        import copy
        from gateway.session_automation import wake_route_envelope
        from gateway.session_events import taken_by_gateway
        session_key, plugin_id = accepted.session_key, accepted.plugin_id
        resendable, clock = bool(accepted.client_message_id), asyncio.get_running_loop().time

        def lane_free():
            return self._in_process_lane_open(authority, adapter, session_key)

        def at_cap():
            return not resendable and self._active_session_limit_message(session_key) is not None

        def lane_open():
            return lane_free() and not at_cap()

        def give_up(why):
            accepted.keep = not accepted.notice_id
            logger.warning("Plugin message injection given up: %s (%s): plugin=%s session=%s", why,
                           accepted.drop_reason, plugin_id, session_key)
            return False
        started, failed = None, 0  # the event of the last failed start, how many of them count
        capped_since = None  # since then nothing but the session cap has held it back
        while True:
            if accepted.reset or not self._is_accepted(accepted) or not self._plugin_injection_accepting():
                return False
            entry = await self.async_session_store.lookup_by_session_key(session_key)
            if entry is None:
                return False
            fifo_open = await asyncio.to_thread(wake_route_envelope, authority, entry) is not None
            if started is not None and taken_by_gateway(started):
                return True  # the start given up on ran after all: never a second turn for it
            if fifo_open:
                admitted = await admit(entry.session_id)  # the route may have moved while this waited
                if admitted is not None:
                    return admitted
            # No await from these checks to the adapter's session guard and the start mark.
            if not (self._is_accepted(accepted) and not accepted.reset and self._plugin_injection_accepting()
                    and lane_open()):
                if self._is_accepted(accepted):
                    self._announce_accepted(accepted)
                    if not (lane_free() and at_cap()):
                        capped_since = None
                    elif capped_since is None:
                        capped_since = clock()
                    elif clock() - capped_since >= _CAP_WAIT_LIMIT_S and not accepted.reset:
                        accepted.drop_reason = "session_limit"
                        return give_up("the session cap stayed reached")
                await asyncio.sleep(_LANE_RETRY_S)
                continue
            capped_since = None
            if failed >= _START_ATTEMPTS:
                return give_up(f"{failed} starts failed")
            started = copy.copy(event)  # a failed start leaves its marks on its own copy
            started.metadata = {**event.metadata, "gateway_session_id": entry.session_id}
            accepted.handing_over = True
            try:
                failure, _turn = await self._start_in_process_turn(authority, adapter, started, session_key)
            except BaseException as exc:
                accepted.handing_over = taken_by_gateway(started)
                if resendable or accepted.handing_over or not isinstance(exc, Exception):
                    raise
                logger.warning("Plugin turn start failed: plugin=%s session=%s", plugin_id, session_key, exc_info=True)
                failure = "error"
            if failure is None:
                logger.info("Plugin message injection dispatched in process: plugin=%s session=%s session_id=%s",
                            plugin_id, session_key, entry.session_id)
                return True
            accepted.drop_reason = failure
            if resendable:
                return False
            accepted.handing_over = False
            failed += failure != "not_started" or lane_open()  # else somebody else took the lane
            await asyncio.sleep(_START_RETRY_S)

    def _in_process_lane_open(self, authority, adapter, session_key: str) -> bool:  # fork: werkbank-chat (WB-1844)
        """An in-process turn (a plugin message, a completion) may start on the route now. Sync: the caller
        enters ``_start_in_process_turn`` with no await after this answer."""
        from gateway.session_ingress_burst import holds_busy_burst
        if session_key in adapter._active_sessions:
            adapter._heal_stale_session_lock(session_key)
        return (session_key not in adapter._active_sessions and not holds_busy_burst(adapter, session_key)
                and authority.in_process_lane_free(session_key))

    async def _start_in_process_turn(  # fork: werkbank-chat (WB-1844)
        self, authority, adapter, event: MessageEvent, session_key: str,
    ) -> tuple[Optional[str], Optional[asyncio.Task]]:
        """Start *event*'s turn beside the FIFO, which claims nothing on the route until the turn holds the
        running slot. ``None`` once the gateway took it, else the reason it never will; and the task that
        runs the turn (None when it is already gone)."""
        authority.in_process_starts.add(session_key)
        try:
            await adapter.handle_message(event)
            task = adapter._session_tasks.get(session_key)
            return await self._await_plugin_turn_start(adapter, event, session_key), task
        finally:
            authority.in_process_starts.discard(session_key)

    async def _await_plugin_turn_start(  # fork: werkbank-chat (WB-1801)
        self, adapter, event: MessageEvent, session_key: str,
    ) -> Optional[str]:
        """``None`` once the gateway took *event* (its turn claimed the running slot, or a busy path queued
        or steered it), else why it never will: ``not_started`` (its task ended, or the adapter gave it up:
        a /stop during the start, a full session limit) or ``start_timeout`` (still in setup after
        ``_START_LIMIT_S``; the start is cancelled, so it cannot run after the sender was told)."""
        from gateway.session_events import taken_by_gateway
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _START_LIMIT_S
        task = adapter._session_tasks.get(session_key)
        while not taken_by_gateway(event) and not self._is_session_running(session_key):
            if task is None or task.done() or adapter._session_tasks.get(session_key) is not task:
                return "not_started"
            if loop.time() >= deadline:
                logger.warning("Plugin turn still not started after %.0fs, cancelling its start: session=%s",
                               _START_LIMIT_S, session_key)
                guard = adapter._active_sessions.get(session_key)
                await adapter.cancel_session_processing(session_key, release_guard=False, discard_pending=False)
                await adapter._drain_pending_after_session_command(session_key, guard)
                return None if taken_by_gateway(event) else "start_timeout"
            await asyncio.wait({task}, timeout=_SLOT_POLL_S)
        return None

    async def _dispatch_plugin_local_injection(self, source: SessionSource, entry, *, content: str,
                                               plugin_id: str, plugin_home: Optional[Path],
                                               **plugin_input: Any) -> bool:  # fork: werkbank-chat
        """A local (CLI/TUI/Desktop) session has no messaging adapter or chat allowlist: the plugin
        turn is committed to its FIFO on the live session's own source and adapter, as a bot delivery
        is, only when the plugin's own profile's authority holds the session (checked before entering
        that scope). Main queued key-less CLI injections into the REPL; this is where they land now.
        fork: ``plugin_input`` = client_message_id / reply_to_message_id / media (``_admit_plugin_injection``)."""
        live = self._plugin_local_session(source, entry.session_key, plugin_home=plugin_home, plugin_id=plugin_id)
        if live is None:
            return False
        async with self._plugin_injection_scope(source, plugin_home):
            return bool(await self._admit_plugin_injection(
                self._adapter_for_source(live.source), live.source, session_key=entry.session_key,
                session_id=entry.session_id, content=content, plugin_id=plugin_id, **plugin_input))

    def _served_profile_for_home(self, home: Optional[Path]) -> Optional[str]:
        """Name of the profile this gateway serves at *home* (a plugin manager's immutable home), or
        ``None`` when this gateway does not serve it."""
        if home is None:
            return None
        from hermes_constants import get_routing_process_hermes_home, hermes_home_key
        key = hermes_home_key(home)
        if getattr(getattr(self, "config", None), "multiplex_profiles", False):
            from gateway.run import _multiplex_profile_homes
            try:
                served = _multiplex_profile_homes(self.config)
            except Exception:
                logger.warning("Plugin message injection: served-profile set unavailable", exc_info=True)
                return None
            return next((name for name, served_home in served if hermes_home_key(served_home) == key), None)
        if hermes_home_key(get_routing_process_hermes_home()) != key:
            return None
        return getattr(self, "_primary_profile_name", None) or self._active_profile_name()

    def _plugin_origin_source(
        self, origin: Mapping[str, Any], *, plugin_home: Optional[Path], plugin_id: str,
    ) -> Optional[SessionSource]:
        """The canonicalized source for a plugin-supplied *origin*, or ``None`` (logged) when the
        plugin may not start a turn there: its profile is not served, the origin is malformed or
        names another profile, that profile has no live adapter for the platform, or the gateway's
        own routing for the chat lands in a different profile."""
        def _refuse(reason: str, *args: Any) -> None:
            logger.warning("Plugin message injection refused: plugin=%s " + reason, plugin_id, *args)

        profile = self._served_profile_for_home(plugin_home)
        if profile is None:
            return _refuse("its profile home %s is not served by this gateway", plugin_home)
        fields = dict(origin)
        requested = fields.pop("profile", None)
        if requested and requested != profile:
            return _refuse("origin names profile %r; plugins may only start sessions in their own profile (%s)",
                           requested, profile)
        try:
            source = SessionSource.from_dict(fields)
        except (KeyError, TypeError, ValueError) as exc:
            return _refuse("invalid origin (%s)", exc)
        where = f"{source.platform.value}/{source.chat_id}"
        adapter = self._adapters_for_profile(profile).get(source.platform)
        if adapter is None:
            return _refuse("no connected %s adapter for profile %s", source.platform.value, profile)
        # Same provenance build_source() stamps on a live inbound event from this adapter, so the
        # identity (receiving bot, runtime profile, authorization home) resolves exactly as it would
        # for a human message in this chat.
        source._transport_adapter_ref = weakref.ref(adapter)
        identity = self._canonicalize(source)
        if identity is None:
            return _refuse("origin %s does not resolve to a served profile", where)
        if identity.runtime_profile != profile:
            return _refuse("origin %s routes to profile %s, not the plugin's profile %s",
                           where, identity.runtime_profile, profile)
        return source

    def _plugin_origin_admissible(self, source: SessionSource, *, plugin_home: Optional[Path], plugin_id: str) -> bool:
        """Under the session authority a plugin turn borrows the connector provenance of a human
        message already committed in that chat, and the gateway never mints it for a chat the
        platform did not deliver: refuse such an origin here, so the plugin gets ``False`` instead of
        a ``True`` for a turn the dispatch then drops. Dispatch rechecks."""
        from gateway.session_authorities import authority_for_home
        from gateway.session_automation import committed_route_envelope
        authority = authority_for_home(self, plugin_home) if plugin_home is not None else None
        if authority is None:
            return True  # no authority: the adapter's normal session path creates the session
        entry = self.session_store.lookup_by_session_key(self._session_key_for_source(source))
        if entry is not None and committed_route_envelope(authority, entry) is not None:
            return True
        logger.warning("Plugin message injection refused: plugin=%s origin=%s/%s has no human message admitted "
                       "yet; a plugin can continue a chat, not open one", plugin_id, source.platform.value,
                       source.chat_id)
        return False

    async def _dispatch_plugin_origin_injection(
        self, *, source: SessionSource, content: str, plugin_id: str,
        client_message_id: Optional[str] = None,  # fork: werkbank-chat
        reply_to_message_id: Optional[str] = None,  # fork: werkbank-chat
        media_urls: Optional[list] = None, media_types: Optional[list] = None,  # fork: werkbank-chat
    ) -> bool:
        """Start (or continue) the session at a plugin-supplied origin through the adapter's normal
        message path: ``get_or_create_session`` creates it, the reply goes back to that chat."""
        target = f"origin={source.platform.value}/{source.chat_id}"
        if not self._plugin_injection_accepting():
            return False
        adapter = self._delivery_adapter_for(source)
        if adapter is None:
            logger.warning("Plugin message injection: adapter for %s went away before dispatch", target)
            return False
        if not self._plugin_injection_authorized(source, plugin_id=plugin_id, target=target):
            return False
        session_key = self._session_key_for_source(source)
        async with self._plugin_injection_scope(source):
            from gateway.session_authorities import active_authority
            if active_authority(self) is not None:
                # The FIFO admits a producer turn only into a session that already holds a
                # committed human turn (its connector provenance is borrowed, never minted), so
                # an origin with no session yet is refused rather than run outside the FIFO.
                entry = await self.async_session_store.lookup_by_session_key(session_key)
                if entry is None:
                    logger.warning("Plugin message injection refused: plugin=%s %s has no session under "
                                   "the session authority yet", plugin_id, target)
                    return False
                return bool(await self._admit_plugin_injection(
                    adapter, source, session_key=session_key, session_id=entry.session_id,
                    content=content, plugin_id=plugin_id,
                    client_message_id=client_message_id, reply_to_message_id=reply_to_message_id,  # fork: werkbank-chat
                    media_urls=media_urls, media_types=media_types))  # fork: werkbank-chat
            await adapter.handle_message(_with_media(MessageEvent(  # fork: werkbank-chat
                text=content, message_type=MessageType.TEXT, source=source, internal=True,
                allow_gateway_control=False,
                reply_anchor_override=reply_to_message_id,  # fork: werkbank-chat
                # Non-strict: the key is pinned against topic recovery, the session may not exist yet.
                metadata={
                    "hermes_plugin_id": plugin_id, "hermes_plugin_injection": True,
                    "gateway_session_key": session_key,
                    **_client_message_id_meta(client_message_id),  # fork: werkbank-chat
                },
            ), media_urls, media_types))  # fork: werkbank-chat
        logger.info("Plugin message injection dispatched: plugin=%s %s session=%s", plugin_id, target, session_key)
        return True

    # ── plugin stop (PluginContext.interrupt_session) ─────────────────────────────  # fork: werkbank-chat

    def _plugin_session_in_own_profile(  # fork: werkbank-chat
        self, session_key: str, *, plugin_home: Optional[Path], plugin_id: str,
        what: str = "Plugin interrupt",  # fork: werkbank-chat
    ) -> bool:
        """True when *session_key* belongs to the profile the plugin's manager lives in.

        The plugin's home must be served by this gateway. Multiplexed, the key's ``agent:<ns>``
        namespace must name that profile; single-profile, every key of this gateway belongs to
        its one served home."""
        profile = self._served_profile_for_home(plugin_home)
        if profile is None:
            logger.warning("%s refused: plugin=%s profile home %s is not served by this gateway",  # fork: werkbank-chat
                           what, plugin_id, plugin_home)
            return False
        key_profile = _session_key_profile(session_key)
        if key_profile is None:
            logger.warning("%s refused: plugin=%s %r is not a gateway session key",  # fork: werkbank-chat
                           what, plugin_id, session_key)
            return False
        if getattr(getattr(self, "config", None), "multiplex_profiles", False) is True and key_profile != profile:
            logger.warning("%s refused: plugin=%s session %s belongs to profile %s, not %s",  # fork: werkbank-chat
                           what, plugin_id, session_key, key_profile, profile)
            return False
        return True

    def _schedule_plugin_session_interrupt(  # fork: werkbank-chat
        self, *, session_key: str, plugin_id: str, plugin_home: Optional[Path] = None,
    ) -> bool:
        """Schedule a ``/stop``-equivalent for *session_key* (thread-safe). ``False`` when refused
        (gateway down, foreign profile) or when no turn runs under that key."""
        loop = getattr(self, "_gateway_loop", None)
        if not getattr(self, "_running", False) or loop is None or loop.is_closed():
            return False
        if not isinstance(session_key, str) or not session_key:
            return False
        if not self._plugin_session_in_own_profile(session_key, plugin_home=plugin_home, plugin_id=plugin_id):
            return False
        if self._running_agents.get(session_key) is None:
            return False
        coro = self._dispatch_plugin_session_interrupt(session_key=session_key, plugin_id=plugin_id)
        return self._submit_plugin_coroutine(coro, loop, plugin_id=plugin_id, target=f"session={session_key}",
                                             what="Plugin interrupt")

    async def _dispatch_plugin_session_interrupt(self, *, session_key: str, plugin_id: str) -> bool:  # fork: werkbank-chat
        """Run the ``/stop`` interrupt for a plugin: same hard interrupt and cleanup, the
        ``agent_loop_stopped`` hook attributed to ``plugin:<plugin_id>``."""
        if not getattr(self, "_running", False):
            return False
        entry = await self.async_session_store.lookup_by_session_key(session_key)
        if entry is None or entry.origin is None:
            return False
        from gateway.session_identity import replace_source
        source = replace_source(self._restored_source(entry))
        if not self._plugin_injection_authorized(source, plugin_id=plugin_id, target=f"session={session_key}"):
            return False
        if self._running_agents.get(session_key) is None:
            return False
        from gateway.run import _INTERRUPT_REASON_STOP
        async with self._plugin_injection_scope(source):
            await self._interrupt_and_clear_session(
                session_key, source, interrupt_reason=_INTERRUPT_REASON_STOP,
                invalidation_reason="plugin_interrupt", hook_reason=f"plugin:{plugin_id}",
            )
        logger.info("Plugin interrupt: plugin=%s session=%s", plugin_id, session_key)
        return True

    async def _admit_plugin_injection(
        self, adapter, source: SessionSource, *, session_key: str, session_id: str, content: str,
        plugin_id: str,
        client_message_id: Optional[str] = None,  # fork: werkbank-chat (WB-1127)
        reply_to_message_id: Optional[str] = None,  # fork: werkbank-chat (WB-1128/1148)
        media_urls: Optional[list] = None, media_types: Optional[list] = None,  # fork: werkbank-chat (WB-1174)
        fallback_without_envelope: bool = False,  # fork: werkbank-chat (WB-1801)
        notice_id: Optional[str] = None,  # fork: WB-1845 — rides the descriptor like the client id
    ) -> Optional[bool]:
        """Under a session authority, commit the plugin turn into the session's durable FIFO as a
        trusted producer admission (the heartbeat / completion seam) instead of running it on the
        in-process lane beside an admitted turn. ``None`` means no authority serves this scope and
        the caller keeps the standalone adapter path; a refused admission is ``False``, logged.

        fork (WB-1801): the plugin's sender-chosen message id and reply anchor ride the admission as its
        plugin descriptor (``session_automation.automation_plugin_descriptor``), so the executed turn's
        user row and ``user.message`` event name the message and the answer quotes the right one; its
        attachments are captured into the durable inputs store first (``capture_native_media``, the
        native media path: size cap, regular files only, held until settled). ``fallback_without_envelope``:
        a route that holds no committed human message yet (``not_found``: a chat untouched since the
        authority took over) answers ``None`` instead of refusing the owner's message; the caller runs it
        on the in-process lane, serialized with the FIFO (``_run_in_process_plugin_turn``)."""
        from gateway.session_authorities import active_authority
        authority = active_authority(self)
        if authority is None:
            return None
        import json
        import uuid
        from gateway.session_ingress_media import abandon_capture, capture_lease, capture_native_media
        from hermes_state_runtime import RuntimeStoreError
        identity = json.dumps([_PLUGIN_PRODUCER, plugin_id, session_key, uuid.uuid4().hex], separators=(",", ":"))
        event = MessageEvent(
            text=content, message_type=MessageType.TEXT, source=source, internal=True,
            allow_gateway_control=False, message_id=identity,
            reply_anchor_override=reply_to_message_id,  # fork: werkbank-chat
            metadata={"gateway_session_key": session_key, "gateway_session_id": session_id,
                      "hermes_plugin_id": plugin_id, "hermes_plugin_injection": True,  # fork: werkbank-chat
                      **_notice_meta(notice_id),  # fork: WB-1845
                      **_client_message_id_meta(client_message_id)},  # fork: werkbank-chat
        )
        with capture_lease(authority) as scope:  # captured bytes are held until commit or refusal
            try:
                if media_urls:  # fork: werkbank-chat — the native capture, off the loop
                    types = list(media_types or [])
                    event._plugin_media = {
                        "media": await asyncio.to_thread(capture_native_media, list(media_urls)),
                        "media_types": types,
                        "message_type": ("photo" if types and all(t.startswith("image/") for t in types)
                                         else "document")}
                await authority.admit_automation(adapter, event, identity)
            except (RuntimeStoreError, ValueError, OSError) as exc:
                if not scope.write_started:
                    await abandon_capture(scope)
                reason = getattr(exc, "reason", type(exc).__name__)
                if fallback_without_envelope and reason == "not_found":  # fork: werkbank-chat (WB-1801)
                    logger.info("Plugin message injection: plugin=%s session=%s has no committed human message "
                                "under the session authority yet; it takes the in-process lane once that is free",
                                plugin_id, session_key)
                    return None
                logger.warning("Plugin message injection refused by the session authority: plugin=%s session=%s (%s)",
                               plugin_id, session_key, reason)
                return False
            except BaseException:
                if not scope.write_started:
                    await abandon_capture(scope)
                raise
        logger.info("Plugin message injection admitted: plugin=%s session=%s session_id=%s",
                    plugin_id, session_key, session_id)
        return True
