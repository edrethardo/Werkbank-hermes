"""fork: werkbank-chat (WB-1844) — completions for a chat that holds no platform message.

The session authority admits a producer turn by borrowing the connector provenance of a human message
committed on the route. A chat whose owner only writes through a plugin (the Werkbank board) holds none:
those turns run in process (``run_plugin_injection._run_in_process_plugin_turn``), and every finished
subagent or background process was refused ``not_found`` until its delivery budget was spent.

Here such a completion starts the same way: on the in-process lane, one turn at a time, serialized with
the FIFO. It never waits while holding a delivery claim. While the lane is busy the callers leave it where
it is (``notice_must_wait``: the async watcher's queue, the process completions' open batch), so every offer
re-runs the ownership pre-flight and takes the FIFO as soon as a platform message is there.

The authority holds no row for such a turn. Its transcript row names the completions it carried
(``notice_row_metadata``) and is the acknowledgement: the ledger says ``delivered`` once that row exists, a
turn that ends without it frees them again, and a restart in between finds it (``notice_in_transcript``).
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Optional

logger = logging.getLogger("gateway.run")

IN_PROCESS_NOTICE_TYPES = frozenset({"async_delegation", "completion"})
_ROW_KEY = "notice_identities"
_ROW_POLL_S, _ROW_POLL_MAX_S = 0.1, 1.0  # how often a started turn's transcript row is looked for


def notice_row_metadata(event: Any) -> dict:
    """``{"notice_identities": [...]}`` for the user row of a turn ``start_notice`` started, else ``{}``."""
    from gateway.session_events import IN_PROCESS_NOTICE_KEY
    metadata = getattr(event, "metadata", None) or {}
    if not getattr(event, "internal", False) or metadata.get(IN_PROCESS_NOTICE_KEY) is not True:
        return {}
    return {_ROW_KEY: sorted({event.message_id, *(metadata.get("automation_identities") or ())})}


def notice_in_transcript(db: Any, session_id: str, identity: str) -> bool:
    """Whether a turn of *session_id*'s conversation (its whole compression lineage) carried *identity*."""
    lineage = db.get_compression_lineage(session_id) or [session_id]
    marks = ",".join("?" * len(lineage))
    with db._read_ctx() as conn:
        rows = conn.execute(
            f"SELECT display_metadata FROM messages WHERE session_id IN ({marks}) AND role='user' "
            "AND display_metadata LIKE ?", (*lineage, f'%"{_ROW_KEY}"%')).fetchall()
    for (raw,) in rows:
        try:
            identities = json.loads(raw).get(_ROW_KEY)
        except (AttributeError, TypeError, ValueError):
            continue
        if isinstance(identities, list) and identity in identities:
            return True
    return False


async def in_process_lane(runner: Any, evt: dict) -> Optional[bool]:
    """``None``: *evt* takes the normal way, whatever that decides. Otherwise it is a completion for a chat
    without a platform message, and this says whether an in-process turn could start there now. Read-only,
    costs no delivery attempt, never raises."""
    if (evt.get("type") not in IN_PROCESS_NOTICE_TYPES or not str(evt.get("session_key") or "").startswith("agent:")
            or getattr(runner, "session_authority", None) is None):
        return None
    try:
        async with runner._completion_event_scope(evt):
            return await _lane_state(runner, evt, str(evt["session_key"]))
    except Exception:  # an unserved profile, an unreadable store: the delivery itself reports it
        logger.debug("In-process lane check failed for %s", evt.get("session_key"), exc_info=True)
        return None


async def _lane_state(runner: Any, evt: dict, route: str) -> Optional[bool]:
    from gateway.config import Platform
    from gateway.session_authorities import active_authority
    from gateway.session_automation import lacks_platform_message
    authority = active_authority(runner)
    entry = runner.session_store.lookup_by_session_key(route) if authority is not None else None
    if (entry is None or entry.suspended or entry.origin is None
            or entry.origin.platform in (Platform.LOCAL, Platform.API_SERVER)):
        return None
    adapter = runner._delivery_adapter_for(runner._restored_source(entry))
    if adapter is None or not await asyncio.to_thread(
            lacks_platform_message, authority, entry, str(evt.get("user_id") or "").strip() or None):
        return None
    return _lane_open(runner, authority, adapter, route)


async def notice_must_wait(runner: Any, evt: dict) -> bool:
    """Whether *evt* needs the in-process lane of its chat and a turn holds it."""
    return await in_process_lane(runner, evt) is False


def _lane_open(runner: Any, authority: Any, adapter: Any, route: str) -> bool:
    # At the session cap a start is answered with a chat message, once per retry: wait instead.
    return (runner._in_process_lane_open(authority, adapter, route)
            and runner._active_session_limit_message(route) is None)


async def _row_written(
    runner: Any, db: Any, route: str, session_id: str, identity: str, turn: Optional[asyncio.Task],
) -> bool:
    """Wait until the transcript holds the row of *identity*'s turn; False when *turn* (its task) ended
    without one. Looks in the session the turn started in and in the one the route runs now: a compression
    moves the turn, a /new after its row moves only the route."""
    pause = _ROW_POLL_S
    while True:
        over = turn is None or turn.done()  # read before the look: a row written up to here is found by it
        entry = runner.session_store.lookup_by_session_key(route)
        for sid in dict.fromkeys((session_id, entry.session_id if entry is not None else session_id)):
            if await asyncio.to_thread(notice_in_transcript, db, sid, identity):
                return True
        if over or turn is None:
            return False
        await asyncio.wait({turn}, timeout=pause)
        pause = min(pause * 2, _ROW_POLL_MAX_S)


class TurnEndedWithoutRow(RuntimeError):
    """The in-process turn ended before its transcript row was written (setup timeout, turn lease, crash) or
    its start failed with nobody else on the lane. Not a refusal: it spends a delivery attempt, so a turn
    that never works ends in ``dropped`` instead of answering the chat with its error forever."""


async def start_notice(runner: Any, authority: Any, adapter: Any, event: Any, evt: dict) -> None:
    """Run the completion the authority refused with ``MissingRouteEnvelope`` as an in-process turn; returns
    once its transcript row is written. Until then the completion is in delivery: the caller keeps its claim,
    and nothing says ``delivered`` that a crash could still lose. Raises ``RuntimeStoreError`` when the turn
    was refused or found the lane taken (no attempt spent), ``TurnEndedWithoutRow`` when its start failed or
    it ended before the row.

    Called with no await since that refusal, which checked the pinned session against the route, and with none
    before the start mark. The pin stays on the event, so the turn's own resolver checks it again."""
    from gateway.session_automation import producer_identity
    from gateway.session_events import IN_PROCESS_NOTICE_KEY
    from hermes_state_runtime import RuntimeStoreError
    route = event.metadata.get("gateway_session_key") or runner.session_store._generate_session_key(event.source)
    if runner._adapter_for_source(event.source) is not adapter:
        raise RuntimeStoreError("admission_conflict")
    if not runner._is_user_authorized_for_source(event.source, allow_adapter_delegation=False):
        raise RuntimeStoreError("permission_denied")
    if not _lane_open(runner, authority, adapter, route):
        raise RuntimeStoreError("session_busy")  # taken since ``notice_must_wait``; refunds the attempt
    session_id = runner.session_store.peek_session_id(route)
    event.message_id = producer_identity(runner, evt)  # as the FIFO restores it; never a reply anchor
    event.metadata.update({"gateway_session_key": route, IN_PROCESS_NOTICE_KEY: True})
    # The resolver offers acknowledged rows again when it cannot confirm the owner; these are not
    # acknowledged yet, and a turn it ends that way comes back through ``TurnEndedWithoutRow``.
    event.metadata.pop("gateway_completion_ids", None)
    failure, turn = await runner._start_in_process_turn(authority, adapter, event, route)
    if failure is not None:
        # ``start_timeout`` held the chat for the whole limit, whoever runs there now. ``not_started`` is a
        # busy chat only while somebody else holds the lane (a message that came in, the session cap).
        if failure == "not_started" and not _lane_open(runner, authority, adapter, route):
            raise RuntimeStoreError("session_busy", detail=failure)
        raise TurnEndedWithoutRow(f"the in-process turn on {route} did not start: {failure}")
    event._admitted_before_drain = True  # a drain that begins now lets the turn run, as for any admitted wake
    logger.info("Completion dispatched in process: session=%s type=%s, no platform message on this chat yet",
                route, evt.get("type"))
    if not await _row_written(runner, authority.db, route, session_id, event.message_id, turn):
        raise TurnEndedWithoutRow(f"the in-process turn on {route} ended before its transcript row was written")
