"""WB-1844: finished subagents and background processes reach a chat whose owner only writes through a
plugin. Such a chat holds no platform message, so the session authority has no provenance to borrow and
refused every completion ``not_found`` until it was dropped. Now the completion runs on the in-process lane
a plugin message takes: once, one turn at a time, never into another session.

Real GatewayRunner, DiscordAdapter, SessionAuthority, FIFO and delegation ledger over SQLite; the agent turn
is a stand-in (the last test runs the real turn code with a scripted agent).
"""
import asyncio
import json
import logging
import queue
import threading
import time
from types import SimpleNamespace

import pytest

from hermes_state_runtime import RuntimeStoreError
from tests.gateway.test_plugin_injection_fallback_serial import _gateway
from tests.waiting import async_wait_until
from tools import async_delegation as ledger

pytestmark = pytest.mark.usefixtures("authority_cwd_in_tmp")  # symbolic profile ids are relative homes


async def _chat(monkeypatch):
    """A chat the board opened: a session, no platform message. ``turns`` = the event of every turn that got
    as far as its transcript row; the real turn code writes it before the first model call. A gate in
    ``before_row`` holds the next turn in its setup, ``no_row`` ends every turn there."""
    gw = await _gateway(monkeypatch)
    gw.sid = gw.runner.session_store.peek_session_id(gw.key)
    gw.pr = SimpleNamespace(completion_queue=queue.Queue())
    gw.turns, gw.entered, gw.before_row, gw.no_row = [], [], None, False
    stand_in = gw.runner._handle_message_with_agent

    async def turn(event, source, quick_key, run_generation):
        gw.entered.append(event)
        if gw.before_row is not None:
            await gw.before_row.wait()
        if gw.no_row:
            return "setup failed"
        gw.turns.append(event)
        _write_row(gw, event)
        return await stand_in(event, source, quick_key, run_generation)
    monkeypatch.setattr(gw.runner, "_handle_message_with_agent", turn)
    return gw


def _write_row(gw, event):
    from gateway.notice_in_process import notice_row_metadata
    if metadata := notice_row_metadata(event):
        session_id = gw.runner.session_store.peek_session_id(event.metadata["gateway_session_key"])
        gw.authority.db.append_message(session_id, "user", event.text, display_kind="internal_notification",
                                       display_metadata=metadata)


def _delegation(gw, name, *, parent=None, key=None):
    evt = {"type": "async_delegation", "session_key": key or gw.key, "parent_session_id": parent or gw.sid,
           "delegation_id": name, "goal": name, "summary": name, "status": "completed", "dispatched_at": time.time()}
    ledger._persist_dispatch(evt)
    ledger._persist_completion(evt, {"status": "completed", "summary": name})
    return evt


def _process(gw, name, *, parent=None):
    return {"type": "completion", "session_id": name, "session_key": gw.key, "parent_session_id": parent or gw.sid,
            "platform": "discord", "chat_type": "dm", "chat_id": "42", "user_id": "42", "started_at": 1.0,
            "command": "make", "exit_code": 0, "completion_reason": "exited", "output": f"out-{name}"}


def _row(name):
    saved = ledger.get_durable_delegation(name)
    return saved["delivery_state"], saved["delivery_attempts"]


async def _tick(gw, *events):
    """One pass of ``_async_delegation_watcher``: the queue plus *events*, grouped as it groups them."""
    pending = list(events)
    while not gw.pr.completion_queue.empty():
        pending.append(gw.pr.completion_queue.get_nowait())
    groups = {}
    for evt in pending:
        evt.pop("_watch_next_retry_at", None)
        gw.runner._enrich_async_delegation_routing(evt)
        groups.setdefault(gw.runner._event_route_key(evt, gw.runner._ASYNC_GROUP_KEY_FIELDS), []).append(evt)
    await gw.runner._deliver_async_delegation_groups(groups, gw.pr)


async def _deliver_process(gw, evt):
    from tools.process_registry import format_process_notification
    return await gw.runner._enqueue_process_completion_notification(format_process_notification(evt), evt)


async def _idle(gw, turns):
    await async_wait_until(lambda: len(gw.done) == turns and not gw.runner._is_session_running(gw.key)
                           and gw.key not in gw.adapter._active_sessions, timeout=15, what=f"{turns} turns to end")


async def _busy_with_a_board_turn(gw, text="Board"):
    gw.turn_gates[text] = asyncio.Event()
    assert await gw.board(text) is True
    await async_wait_until(lambda: gw.started == [(text, False)], what="the board turn")
    return gw.turn_gates[text]


# ── a chat without a platform message ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_finished_subagent_runs_as_one_internal_turn(monkeypatch):
    gw = await _chat(monkeypatch)
    await _tick(gw, _delegation(gw, "sub-1"))
    await _idle(gw, 1)
    [event] = gw.turns
    assert "sub-1" in event.text and "INTERNAL NOTIFICATION" in event.text
    assert event.internal is True and "hermes_plugin_injection" not in event.metadata
    assert _row("sub-1") == ("delivered", 1)
    assert gw.rows() == [] and not gw.authority.in_process_starts and gw.pr.completion_queue.empty()


@pytest.mark.asyncio
async def test_a_finished_process_runs_as_one_internal_turn(monkeypatch):
    gw = await _chat(monkeypatch)
    assert await _deliver_process(gw, _process(gw, "proc-1")) is True
    await _idle(gw, 1)
    assert "out-proc-1" in gw.turns[0].text and gw.turns[0].internal is True
    assert await _deliver_process(gw, _process(gw, "proc-1")) is not False  # the same exit offered again
    await asyncio.sleep(0.1)
    assert len(gw.turns) == 1


@pytest.mark.asyncio
async def test_a_completion_offered_twice_runs_once(monkeypatch):
    gw = await _chat(monkeypatch)
    evt = _delegation(gw, "sub-1")
    await asyncio.gather(_tick(gw, dict(evt)), _tick(gw, dict(evt)))
    await _idle(gw, 1)
    await _tick(gw, dict(evt))
    await asyncio.sleep(0.1)
    assert len(gw.turns) == 1 and _row("sub-1") == ("delivered", 1)


@pytest.mark.asyncio
async def test_a_turn_over_before_anybody_looks_is_still_booked(monkeypatch):
    """The turn ends between two looks at the running slot: its start mark proves it ran."""
    from gateway import run_plugin_injection
    monkeypatch.setattr(run_plugin_injection, "_SLOT_POLL_S", 5.0)  # the next look comes after the turn's end
    gw = await _chat(monkeypatch)
    turns = []

    async def turn(event, *_args):
        turns.append(event)
        _write_row(gw, event)
        return None
    monkeypatch.setattr(gw.runner, "_handle_message_with_agent", turn)
    evt = _delegation(gw, "sub-1")
    await _tick(gw, evt)
    await _tick(gw)
    assert len(turns) == 1 and _row("sub-1") == ("delivered", 1) and gw.pr.completion_queue.empty()


@pytest.mark.asyncio
async def test_subagents_that_finish_together_share_one_turn(monkeypatch):
    gw = await _chat(monkeypatch)
    names = ["sub-1", "sub-2", "sub-3"]
    await _tick(gw, *(_delegation(gw, name) for name in names))
    await _idle(gw, 1)
    assert all(name in gw.turns[0].text for name in names)
    assert [_row(name) for name in names] == [("delivered", 1)] * 3


# ── a turn is running ───────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_subagents_wait_for_the_running_turn_without_spending_attempts(monkeypatch):
    gw = await _chat(monkeypatch)
    gate = await _busy_with_a_board_turn(gw)
    await _tick(gw, _delegation(gw, "sub-1"))
    for _ in range(12):  # more passes than the ledger has attempts
        started = time.monotonic()
        await _tick(gw)
        assert time.monotonic() - started < 2, "the watcher must not wait for the turn"
    assert _row("sub-1") == ("pending", 0) and len(gw.turns) == 1
    late = _delegation(gw, "sub-2")  # finishes while the first one waits: one turn for both
    gate.set()
    await _idle(gw, 1)
    await _tick(gw, late)
    await _idle(gw, 2)
    assert "sub-1" in gw.turns[1].text and "sub-2" in gw.turns[1].text
    assert _row("sub-1") == _row("sub-2") == ("delivered", 1) and gw.peak == 1


@pytest.mark.asyncio
async def test_processes_wait_for_the_running_turn_and_share_the_next(monkeypatch):
    from gateway import run_notifications
    monkeypatch.setattr(run_notifications, "_IN_PROCESS_LANE_RETRY_S", 0.02, raising=False)
    gw = await _chat(monkeypatch)
    gate = await _busy_with_a_board_turn(gw)
    waiting = [asyncio.create_task(_deliver_process(gw, _process(gw, "proc-1")))]
    await asyncio.sleep(0.4)
    waiting.append(asyncio.create_task(_deliver_process(gw, _process(gw, "proc-2"))))
    await asyncio.sleep(0.4)
    assert not any(task.done() for task in waiting) and len(gw.turns) == 1
    gate.set()
    assert await asyncio.wait_for(asyncio.gather(*waiting), 10) == [True, True]
    await _idle(gw, 2)
    assert "out-proc-1" in gw.turns[1].text and "out-proc-2" in gw.turns[1].text and gw.peak == 1


@pytest.mark.asyncio
async def test_a_process_result_the_running_turn_read_itself_is_not_announced(monkeypatch):
    from gateway import run_notifications
    from tools.process_registry import process_registry
    monkeypatch.setattr(run_notifications, "_IN_PROCESS_LANE_RETRY_S", 0.02, raising=False)
    gw = await _chat(monkeypatch)
    gate = await _busy_with_a_board_turn(gw)
    waiting = asyncio.create_task(_deliver_process(gw, _process(gw, "proc-1")))
    await asyncio.sleep(0.4)
    monkeypatch.setattr(process_registry, "_completion_consumed", {"proc-1"})
    gate.set()
    assert await asyncio.wait_for(waiting, 10) is None
    await asyncio.sleep(0.1)
    assert len(gw.turns) == 1


@pytest.mark.asyncio
async def test_a_process_beaten_to_the_lane_waits_again_and_spends_no_attempt(monkeypatch):
    """The lane was free at the check and taken at the start: the watcher's eight attempts stay untouched."""
    from gateway import notice_in_process, run_notifications
    monkeypatch.setattr(run_notifications, "_IN_PROCESS_LANE_RETRY_S", 0.02)
    gw = await _chat(monkeypatch)
    gate = await _busy_with_a_board_turn(gw)
    real, calls = notice_in_process.in_process_lane, []

    async def free_at_first(runner, evt):
        calls.append(1)
        return True if len(calls) == 1 else await real(runner, evt)
    monkeypatch.setattr(notice_in_process, "in_process_lane", free_at_first)
    waiting = asyncio.create_task(_deliver_process(gw, _process(gw, "proc-1")))
    await async_wait_until(lambda: len(calls) > 3, what="the completion to wait again")
    assert not waiting.done()
    gate.set()
    assert await asyncio.wait_for(waiting, 10) is True
    await _idle(gw, 2)
    assert gw.peak == 1


@pytest.mark.asyncio
async def test_the_chat_hears_of_a_waiting_process_at_once_and_only_once(monkeypatch):
    """The process watcher itself: its receipt goes out while the launching turn still runs, the result
    after it, and the wait costs none of the watcher's attempts."""
    from gateway import run_notifications
    from gateway.platforms.base import SendResult
    from tools.process_registry import process_registry
    monkeypatch.setattr(run_notifications, "_IN_PROCESS_LANE_RETRY_S", 0.02, raising=False)
    monkeypatch.setattr(run_notifications, "_MAX_COMPLETION_INJECTION_ATTEMPTS", 1)
    gw = await _chat(monkeypatch)
    sent = []

    async def send(chat_id, content, reply_to=None, metadata=None):
        sent.append(content)
        return SendResult(success=True, message_id="sent")
    monkeypatch.setattr(gw.adapter, "send", send)
    monkeypatch.setattr(gw.runner, "_load_background_notifications_mode", lambda: "concise")
    process = SimpleNamespace(
        id="proc-1", exited=True, exit_code=0, output_buffer="out-proc-1", command="make", started_at=1.0,
        owner_task_id="", task_id="", parent_session_id=gw.sid, completion_reason="exited", termination_source="")
    monkeypatch.setattr(process_registry, "get", lambda _sid: process)
    gate = await _busy_with_a_board_turn(gw)
    watcher = asyncio.create_task(gw.runner._watch_process({
        **_process(gw, "proc-1"), "check_interval": 0.01, "notify_on_complete": True}))
    await async_wait_until(lambda: sent, what="the receipt")
    await asyncio.sleep(0.3)
    assert len(sent) == 1 and "make" in sent[0] and not watcher.done()
    gate.set()
    await asyncio.wait_for(watcher, 10)
    await _idle(gw, 2)
    assert "out-proc-1" in gw.turns[1].text and sorted(sent[1:]) == ["ok", "ok"]


@pytest.mark.asyncio
async def test_a_slow_start_does_not_hold_up_the_watcher(monkeypatch):
    from gateway import run_notifications
    monkeypatch.setattr(run_notifications, "_IN_PROCESS_START_GRACE_S", 0.1, raising=False)
    gw = await _chat(monkeypatch)
    release, admit_event = asyncio.Event(), gw.runner._hm_admit_event

    async def slow_setup(event):
        await release.wait()
        return await admit_event(event)
    monkeypatch.setattr(gw.runner, "_hm_admit_event", slow_setup)
    evt = _delegation(gw, "sub-1")
    await asyncio.wait_for(_tick(gw, evt), 3)
    assert _row("sub-1") == ("pending", 1), "not acknowledged before the turn holds the slot"
    assert gw.runner._notices_still_starting() == [evt]  # an idle restart still counts it
    release.set()
    await _idle(gw, 1)
    await async_wait_until(lambda: _row("sub-1") == ("delivered", 1), what="the acknowledgement")
    assert gw.runner._notices_still_starting() == []


@pytest.mark.asyncio
async def test_slow_starts_in_several_chats_share_one_wait(monkeypatch):
    from gateway import run_notifications
    monkeypatch.setattr(run_notifications, "_IN_PROCESS_START_GRACE_S", 1.0)
    gw = await _chat(monkeypatch)
    release, in_setup, admit_event = asyncio.Event(), [], gw.runner._hm_admit_event

    async def slow_setup(event):
        in_setup.append(event)
        await release.wait()
        return await admit_event(event)
    monkeypatch.setattr(gw.runner, "_hm_admit_event", slow_setup)
    events = [_delegation(gw, "sub-1")]
    for chat in ("43", "44", "45"):
        entry = gw.runner.session_store.get_or_create_session(
            gw.adapter.build_source(chat_id=chat, chat_type="dm", user_id="42"))
        events.append(_delegation(gw, f"sub-{chat}", parent=entry.session_id, key=entry.session_key))
    started = time.monotonic()
    await _tick(gw, *events)
    assert time.monotonic() - started < 2.5, "one wait for all of them, not one for each"
    assert len(in_setup) == 4 and gw.runner._notices_still_starting() == events
    release.set()
    await async_wait_until(lambda: not gw.runner._notices_still_starting(), timeout=15, what="the four turns")
    assert [_row(evt["delegation_id"]) for evt in events] == [("delivered", 1)] * 4


@pytest.mark.asyncio
@pytest.mark.parametrize("human", [False, True], ids=["no platform message", "platform message"])
async def test_the_transcript_is_never_searched_on_the_event_loop(monkeypatch, human):
    """A long transcript would stop every chat for as long as the search takes."""
    from gateway import notice_in_process
    gw = await _chat(monkeypatch)
    if human:
        await gw.human("Mensch")
        await _idle(gw, 1)
    search, loop_thread, threads = notice_in_process.notice_in_transcript, threading.get_ident(), []

    def searched(*args):
        threads.append(threading.get_ident())
        return search(*args)
    monkeypatch.setattr(notice_in_process, "notice_in_transcript", searched)
    await _tick(gw, _delegation(gw, "sub-1"))
    await async_wait_until(lambda: _row("sub-1") == ("delivered", 1), what="the subagent's result")
    await _idle(gw, 1 + human)
    assert threads and loop_thread not in threads
    threads.clear()
    assert await _deliver_process(gw, _process(gw, "proc-1")) is True
    assert threads and loop_thread not in threads


@pytest.mark.asyncio
async def test_a_start_that_never_took_the_slot_is_offered_again(monkeypatch):
    gw = await _chat(monkeypatch)
    gw.adapter.set_message_handler(lambda _event: asyncio.sleep(0))  # ends without a turn
    for attempt in range(3):
        await _tick(gw, *([] if attempt else [_delegation(gw, "sub-1")]))
        await async_wait_until(lambda: gw.key not in gw.adapter._active_sessions, what="the start to end")
    # Nobody else held the lane: the start itself failed, and that is no busy chat.
    assert _row("sub-1") == ("pending", 3) and not gw.authority.in_process_starts
    gw.adapter.set_message_handler(gw.runner._handle_message)
    await _tick(gw)
    await _idle(gw, 1)
    assert _row("sub-1") == ("delivered", 4)


# ── never into another session, never without permission ────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["async_delegation", "completion"])
async def test_after_new_nothing_reaches_the_fresh_session(monkeypatch, kind):
    from gateway import run_notifications
    from gateway.platforms.event import MessageEvent
    monkeypatch.setattr(run_notifications, "_IN_PROCESS_LANE_RETRY_S", 0.02, raising=False)
    gw = await _chat(monkeypatch)
    gate = await _busy_with_a_board_turn(gw)
    if kind == "completion":
        waiting = asyncio.create_task(_deliver_process(gw, _process(gw, "proc-1")))
        await asyncio.sleep(0.3)
    else:
        await _tick(gw, _delegation(gw, "sub-1"))
    source = gw.adapter.build_source(chat_id="42", chat_type="dm", user_id="42")
    await gw.runner._handle_reset_command(MessageEvent(text="/new", source=source))
    assert gw.runner.session_store.peek_session_id(gw.key) != gw.sid
    gate.set()
    await _idle(gw, 1)
    if kind == "completion":
        assert await asyncio.wait_for(waiting, 10) is None
    else:
        await _tick(gw)
        assert _row("sub-1")[0] == "dropped" and gw.pr.completion_queue.empty()
    await asyncio.sleep(0.2)
    assert len(gw.turns) == 1


@pytest.mark.asyncio
async def test_new_between_the_preflight_and_the_start_is_refused(monkeypatch):
    """The pre-flight proved the owner, then /new moved the route: the refusal is the pin's, not the lane's."""
    gw = await _chat(monkeypatch)
    evt = {**_process(gw, "proc-1"), "proven_session_id": gw.sid}
    assert gw.runner.session_store.reset_session(gw.key).session_id != gw.sid
    from gateway.wake import WakeNotAccepted
    with pytest.raises(WakeNotAccepted) as refused:
        await gw.runner._inject_watch_notification("text", evt, raise_not_accepted=True)
    assert refused.value.reason == "admission_conflict" and gw.turns == []


@pytest.mark.asyncio
async def test_a_foreign_sessions_result_never_lands_here(monkeypatch):
    gw = await _chat(monkeypatch)
    gw.authority.db.create_session("foreign", source="discord")
    for _ in range(3):
        await _tick(gw, *([] if _ else [_delegation(gw, "sub-1", parent="foreign")]))
    assert await _deliver_process(gw, _process(gw, "proc-1", parent="foreign")) is not True
    await asyncio.sleep(0.2)
    assert gw.turns == [] and _row("sub-1")[0] != "delivered"


@pytest.mark.asyncio
async def test_a_sender_who_lost_access_starts_nothing(monkeypatch, caplog):
    gw = await _chat(monkeypatch)
    monkeypatch.setenv("DISCORD_ALLOWED_USERS", "7")
    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        await _tick(gw, _delegation(gw, "sub-1"))
        assert await _deliver_process(gw, _process(gw, "proc-1")) is False
    assert gw.turns == [] and _row("sub-1")[0] == "pending" and "permission_denied" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["not_found", "admission_conflict", "permission_denied"])
async def test_every_other_refusal_stays_a_refusal(monkeypatch, reason):
    """``not_found`` alone says nothing: only the missing platform message opens the in-process lane."""
    gw = await _chat(monkeypatch)

    async def refuse(*_args, **_kwargs):
        raise RuntimeStoreError(reason)
    monkeypatch.setattr(gw.authority, "admit_automation", refuse)
    await _tick(gw, _delegation(gw, "sub-1"))
    assert await _deliver_process(gw, _process(gw, "proc-1")) is False
    await asyncio.sleep(0.1)
    assert gw.turns == [] and _row("sub-1")[0] == "pending"


@pytest.mark.asyncio
async def test_a_platform_message_of_another_sender_is_not_a_missing_one(monkeypatch):
    gw = await _chat(monkeypatch)
    await gw.human("Mensch")
    await _idle(gw, 1)
    evt = {**_process(gw, "proc-1"), "user_id": "7"}
    assert await gw.runner._inject_watch_notification("text", evt) is False
    assert evt["_refusal_permanent"] is True and len(gw.turns) == 1


@pytest.mark.asyncio
async def test_a_dropped_result_is_not_sent_later(monkeypatch):
    gw = await _chat(monkeypatch)
    evt = _delegation(gw, "sub-1")
    assert ledger.claim_completion_delivery("sub-1", "c") and ledger.drop_completion_delivery("sub-1", "c")
    restored = queue.Queue()
    ledger.restore_undelivered_completions(restored)
    assert restored.empty()
    await _tick(gw, evt)
    await asyncio.sleep(0.1)
    assert gw.turns == [] and _row("sub-1")[0] == "dropped"


# ── the ledger is acknowledged by the transcript row, not by the start ──────────────────────


async def _hold_before_the_row(gw, *events):
    """The turn holds the running slot, its transcript row is not written yet."""
    gw.before_row = asyncio.Event()
    tick = asyncio.create_task(_tick(gw, *events))
    await async_wait_until(lambda: gw.entered, what="the turn to hold the slot")
    await asyncio.sleep(0.3)
    return tick


async def _die(gw, monkeypatch, *tasks):
    """The gateway dies here: nobody settles a claim any more, nothing in memory is left, no task goes on.
    The next process finds the dead one's claims expired."""
    settle = gw.runner._settle_durable_claim
    monkeypatch.setattr(gw.runner, "_settle_durable_claim", lambda *_args: None)
    deliveries = list(getattr(gw.runner, "_async_groups_starting", {}))
    await gw.adapter.cancel_session_processing(gw.key)
    for task in (*tasks, *deliveries):
        task.cancel()
    await asyncio.gather(*tasks, *deliveries, return_exceptions=True)
    await async_wait_until(lambda: not gw.runner._is_session_running(gw.key), what="the dead turn to be gone")
    monkeypatch.setattr(gw.runner, "_settle_durable_claim", settle)
    gw.runner._completion_deliveries_delivered.clear()
    gw.runner._completion_deliveries_inflight.clear()
    gw.pr.completion_queue = queue.Queue()
    gw.before_row = None
    with ledger._DB_LOCK, ledger._transaction() as conn:
        conn.execute("UPDATE async_delegations SET delivery_claimed_at=0")


@pytest.mark.asyncio
async def test_a_crash_after_the_start_and_before_the_row_loses_nothing(monkeypatch):
    gw = await _chat(monkeypatch)
    names = ["sub-1", "sub-2"]
    tick = await _hold_before_the_row(gw, *(_delegation(gw, name) for name in names))
    assert [_row(name) for name in names] == [("pending", 1)] * 2, "acknowledged before the row exists"
    await _die(gw, monkeypatch, tick)
    assert gw.turns == [] and [_row(name) for name in names] == [("pending", 1)] * 2
    ledger.restore_undelivered_completions(gw.pr.completion_queue)
    await _tick(gw)
    await _idle(gw, 1)
    assert len(gw.turns) == 1 and all(name in gw.turns[0].text for name in names)
    await async_wait_until(lambda: [_row(name)[0] for name in names] == ["delivered"] * 2, what="the booking")


@pytest.mark.asyncio
async def test_a_completion_in_delivery_is_not_offered_a_second_time(monkeypatch):
    """Not by a second copy, not by the orphan sweep once the claim lease ran out."""
    gw = await _chat(monkeypatch)
    names = ["sub-1", "sub-2"]
    events = [_delegation(gw, name) for name in names]
    tick = await _hold_before_the_row(gw, *events)
    assert ledger.sweep_orphaned_completions(gw.pr.completion_queue, now=time.time() + 3600) == 0
    await _tick(gw, *(dict(evt) for evt in events))  # the lane is taken: the copies wait, unclaimed
    assert len(gw.entered) == 1 and [_row(name) for name in names] == [("pending", 1)] * 2
    gw.before_row.set()
    await tick
    await _idle(gw, 1)
    await async_wait_until(lambda: [_row(name) for name in names] == [("delivered", 1)] * 2, what="the booking")
    await _tick(gw)  # the copies that waited
    await asyncio.sleep(0.2)
    assert len(gw.entered) == 1 and gw.pr.completion_queue.empty()
    assert not ledger._held_copies


@pytest.mark.asyncio
async def test_a_setup_timeout_frees_the_completion_for_the_next_try(monkeypatch):
    """The real setup guard ends the turn after it took the slot: the result is offered again."""
    gw = await _chat(monkeypatch)
    later = gw.runner._handle_message_with_agent
    monkeypatch.setattr(gw.runner, "_handle_message_with_agent",
                        type(gw.runner)._handle_message_with_agent.__get__(gw.runner))
    monkeypatch.setenv("HERMES_AGENT_TIMEOUT", "0.5")
    monkeypatch.setattr(gw.runner, "_hmwa_prepare_turn", lambda *_args, **_kw: asyncio.sleep(60))
    evt = _delegation(gw, "sub-1")
    await asyncio.wait_for(_tick(gw, evt), 10)
    await async_wait_until(lambda: not gw.pr.completion_queue.empty(), what="the completion to come back")
    assert _row("sub-1") == ("pending", 1)  # an attempt is spent: a setup that never works ends in ``dropped``
    assert not gw.runner._completion_deliveries_inflight and not ledger._held_copies
    monkeypatch.setattr(gw.runner, "_handle_message_with_agent", later)
    await async_wait_until(lambda: gw.key not in gw.adapter._active_sessions, what="the failed turn to end")
    await _tick(gw)
    await _idle(gw, 1)
    assert len(gw.turns) == 1 and _row("sub-1") == ("delivered", 2)


@pytest.mark.asyncio
async def test_turns_that_never_write_a_row_use_up_the_attempts(monkeypatch):
    gw = await _chat(monkeypatch)
    gw.no_row = True
    for attempt in range(12):
        await _tick(gw, *([] if attempt else [_delegation(gw, "sub-1")]))
        await async_wait_until(lambda: gw.key not in gw.adapter._active_sessions, what="the turn to end")
    assert len(gw.entered) == ledger._MAX_DELIVERY_ATTEMPTS and _row("sub-1")[0] == "dropped"


def _failed_task(gw, index, name="batch-1"):
    """The early notice of one failed task while its batch still runs: the ledger holds no row for it."""
    return {"type": "async_delegation", "task_failure_notice": True, "is_batch": True, "n_tasks": 3,
            "session_key": gw.key, "parent_session_id": gw.sid, "delegation_id": name, "status": "error",
            "results": [{"task_index": index, "status": "error", "error": f"boom-{index}"}],
            "dispatched_at": time.time()}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["one notice", "two notices", "completion older than the ledger"])
async def test_an_event_without_a_ledger_row_stops_starting_turns_too(monkeypatch, caplog, kind):
    gw = await _chat(monkeypatch)
    gw.no_row = True
    events = [_failed_task(gw, 0), *([_failed_task(gw, 1)] if kind == "two notices" else [])]
    if kind == "completion older than the ledger":
        events = [{"type": "async_delegation", "session_key": gw.key, "parent_session_id": gw.sid,
                   "delegation_id": "old-1", "goal": "old", "summary": "old", "status": "completed"}]
    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        for attempt in range(12):
            await _tick(gw, *([] if attempt else events))
            await async_wait_until(lambda: gw.key not in gw.adapter._active_sessions, what="the turn to end")
    assert len(gw.entered) == ledger._MAX_DELIVERY_ATTEMPTS and gw.pr.completion_queue.empty()
    assert caplog.text.count("ended without a transcript row; giving it up") == len(events)
    assert not ledger._held_copies and not gw.runner._completion_deliveries_inflight


@pytest.mark.asyncio
async def test_a_failed_task_notice_survives_a_few_turns_without_a_row(monkeypatch):
    gw = await _chat(monkeypatch)
    gw.no_row = True
    for attempt in range(3):
        await _tick(gw, *([] if attempt else [_failed_task(gw, 0)]))
        await async_wait_until(lambda: gw.key not in gw.adapter._active_sessions, what="the turn to end")
    gw.no_row = False
    await _tick(gw)
    await _idle(gw, 1)
    assert "boom-0" in gw.turns[0].text and gw.pr.completion_queue.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["result", "notice"])
async def test_starts_that_hang_until_the_limit_use_up_the_attempts(monkeypatch, kind):
    from gateway import run_plugin_injection
    monkeypatch.setattr(run_plugin_injection, "_START_LIMIT_S", 0.1)
    gw = await _chat(monkeypatch)
    hung = []

    async def hung_setup(event):
        hung.append(event)
        await asyncio.sleep(60)
    monkeypatch.setattr(gw.runner, "_hm_admit_event", hung_setup)
    evt = _delegation(gw, "sub-1") if kind == "result" else _failed_task(gw, 0)
    for attempt in range(12):
        await _tick(gw, *([] if attempt else [evt]))
        await async_wait_until(lambda: gw.key not in gw.adapter._active_sessions, what="the start to end")
    assert len(hung) == ledger._MAX_DELIVERY_ATTEMPTS and gw.pr.completion_queue.empty()
    assert kind == "notice" or _row("sub-1") == ("dropped", ledger._MAX_DELIVERY_ATTEMPTS)


@pytest.mark.asyncio
async def test_a_process_whose_start_hangs_spends_an_attempt_even_when_the_lane_is_taken_again(monkeypatch):
    """Back into the open batch only when another turn was the reason: else it would retry without end."""
    from gateway import notice_in_process, run_plugin_injection
    monkeypatch.setattr(run_plugin_injection, "_START_LIMIT_S", 0.1)
    gw = await _chat(monkeypatch)
    monkeypatch.setattr(gw.runner, "_hm_admit_event", lambda _event: asyncio.sleep(60))
    calls = []

    async def taken_after_the_first_look(_runner, _evt):
        calls.append(1)
        return len(calls) == 1
    monkeypatch.setattr(notice_in_process, "in_process_lane", taken_after_the_first_look)
    assert await asyncio.wait_for(_deliver_process(gw, _process(gw, "proc-1")), 10) is False


@pytest.mark.asyncio
async def test_a_lane_taken_at_the_start_is_refunded(monkeypatch):
    """Free at the watcher's look, taken when the turn is about to start: busy costs no attempt."""
    from gateway import notice_in_process
    gw = await _chat(monkeypatch)
    lane_open, looks = notice_in_process._lane_open, []

    def taken_at_the_start(*args):
        looks.append(1)
        return lane_open(*args) if len(looks) % 2 else False
    monkeypatch.setattr(notice_in_process, "_lane_open", taken_at_the_start)
    for attempt in range(10):
        await _tick(gw, *([] if attempt else [_delegation(gw, "sub-1")]))
    assert _row("sub-1") == ("pending", 0) and gw.entered == [] and len(looks) == 20


@pytest.mark.asyncio
async def test_a_start_that_lost_the_last_free_session_is_refunded(monkeypatch):
    gw = await _chat(monkeypatch)

    async def session_cap_reached(_event):
        monkeypatch.setattr(gw.runner, "_active_session_limit_message", lambda _route: "full")
    gw.adapter.set_message_handler(session_cap_reached)
    await _tick(gw, _delegation(gw, "sub-1"))
    assert _row("sub-1") == ("pending", 0) and gw.entered == [] and gw.pr.completion_queue.qsize() == 1


# ── one delivery at a time per chat ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("same_pass", [False, True], ids=["next pass", "same pass"])
async def test_a_later_group_waits_for_the_delivery_of_its_chat_and_no_other(monkeypatch, same_pass):
    """An admission that hangs longer than a pass waits for it: a later result of the same chat must not
    overtake it, another chat goes on."""
    from gateway import run_notifications
    monkeypatch.setattr(run_notifications, "_ADMISSION_LIMIT_S", 0.1)
    gw = await _chat(monkeypatch)
    await gw.human("Mensch")
    await _idle(gw, 1)
    release, admit, order = asyncio.Event(), gw.authority.admit_automation, []

    async def slow_admission(adapter, event, identity, **kwargs):
        order.append(json.loads(identity)[1])
        if order[-1] == "sub-1":
            await release.wait()
        return await admit(adapter, event, identity, **kwargs)
    monkeypatch.setattr(gw.authority, "admit_automation", slow_admission)
    other = gw.runner.session_store.get_or_create_session(
        gw.adapter.build_source(chat_id="43", chat_type="dm", user_id="42"))
    first = _delegation(gw, "sub-1")
    # Another group of the same chat: a notice never shares a turn with a final result.
    later = [_failed_task(gw, 0), _delegation(gw, "sub-43", parent=other.session_id, key=other.session_key)]
    if same_pass:
        await _tick(gw, first, *later)
    else:
        await _tick(gw, first)
        await _tick(gw, *later)
    await async_wait_until(lambda: _row("sub-43") == ("delivered", 1), what="the other chat's result")
    assert order == ["sub-1", "sub-43"] and list(gw.pr.completion_queue.queue) == [later[0]]
    release.set()
    await async_wait_until(lambda: _row("sub-1") == ("delivered", 1), what="the first result")
    await async_wait_until(lambda: not gw.runner._notices_still_starting(), what="the deliveries to end")
    await _tick(gw)
    await async_wait_until(lambda: len(gw.turns) == 4, timeout=15, what="the notice's turn")
    assert order == ["sub-1", "sub-43", "batch-1"] and gw.pr.completion_queue.empty()


# ── what an acknowledgement needs ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_process_result_is_delivered_with_its_row_and_not_before(monkeypatch):
    gw = await _chat(monkeypatch)
    gw.no_row = True
    assert await _deliver_process(gw, _process(gw, "proc-1")) is False
    await async_wait_until(lambda: gw.key not in gw.adapter._active_sessions, what="the turn to end")
    gw.no_row, gw.before_row = False, asyncio.Event()
    waiting = asyncio.create_task(_deliver_process(gw, _process(gw, "proc-1")))
    await async_wait_until(lambda: len(gw.entered) == 2, what="the second turn")
    await asyncio.sleep(0.3)
    assert not waiting.done()
    gw.before_row.set()
    assert await asyncio.wait_for(waiting, 10) is True and len(gw.turns) == 1


@pytest.mark.asyncio
async def test_a_row_in_the_session_the_turn_started_in_counts_after_new(monkeypatch):
    """/new right after the row was written: the result ran, it is not dropped as undeliverable."""
    gw = await _chat(monkeypatch)

    async def turn(event, *_args):
        _write_row(gw, event)
        assert gw.runner.session_store.reset_session(gw.key).session_id != gw.sid
        return "ok"
    monkeypatch.setattr(gw.runner, "_handle_message_with_agent", turn)
    await _tick(gw, _delegation(gw, "sub-1"))
    await async_wait_until(lambda: _row("sub-1") == ("delivered", 1), what="the booking")


def test_the_row_the_gateway_writes_itself_names_the_completion():
    """A turn that fails before the agent persisted it: the gateway writes the user row."""
    from gateway.notice_in_process import notice_row_metadata
    from gateway.run_turn_persistence import GatewayTurnPersistenceMixin
    from gateway.session_events import IN_PROCESS_NOTICE_KEY
    event = SimpleNamespace(message_id='["async_delegation","sub-1",""]', internal=True, text="text",
                            metadata={IN_PROCESS_NOTICE_KEY: True})
    prepared = SimpleNamespace(persist_user_message=None, message_text="text", persist_user_timestamp=None,
                               persist_user_display_kind=None, persistence_owner=None)
    row = GatewayTurnPersistenceMixin._hmwa_user_transcript_entry(event, prepared, 0.0)
    assert row["display_metadata"]["notice_identities"] == notice_row_metadata(event)["notice_identities"]


@pytest.mark.asyncio
async def test_a_crash_after_the_row_only_books(monkeypatch):
    """The turn wrote its row, the gateway died before the acknowledgement: booked, not run again."""
    gw = await _chat(monkeypatch)
    names, settle = ["sub-1", "sub-2"], gw.runner._settle_durable_claim
    monkeypatch.setattr(gw.runner, "_settle_durable_claim", lambda *_args: None)
    await _tick(gw, *(_delegation(gw, name) for name in names))
    await _idle(gw, 1)
    monkeypatch.setattr(gw.runner, "_settle_durable_claim", settle)
    assert [_row(name)[0] for name in names] == ["pending", "pending"]
    await _die(gw, monkeypatch)
    ledger.restore_undelivered_completions(gw.pr.completion_queue)
    await _tick(gw)
    await async_wait_until(lambda: [_row(name)[0] for name in names] == ["delivered"] * 2, what="the booking")
    assert len(gw.entered) == 1


# ── a platform message is there: the old way, unchanged ─────────────────────────────────────


@pytest.mark.asyncio
async def test_with_a_platform_message_the_fifo_takes_it_as_before(monkeypatch):
    gw = await _chat(monkeypatch)
    await gw.human("Mensch")
    await _idle(gw, 1)
    await _tick(gw, _delegation(gw, "sub-1"))
    assert await _deliver_process(gw, _process(gw, "proc-1")) is True
    await _idle(gw, 3)
    assert [admitted for _text, admitted in gw.started] == [True, True, True] and _row("sub-1") == ("delivered", 1)
    await async_wait_until(lambda: [outcome for *_rest, outcome in gw.rows()] == ["completed"] * 3,
                           what="the rows to settle")


@pytest.mark.asyncio
async def test_a_platform_message_that_arrives_meanwhile_opens_the_fifo(monkeypatch):
    gw = await _chat(monkeypatch)
    gate = await _busy_with_a_board_turn(gw)
    await _tick(gw, _delegation(gw, "sub-1"))
    await gw.human("Mensch")
    await async_wait_until(lambda: gw.rows(), what="the human message to be admitted")
    await _tick(gw)  # the board turn still runs, but the FIFO can hold it now
    assert _row("sub-1") == ("delivered", 1) and len(gw.rows()) == 2
    gate.set()
    await _idle(gw, 3)
    assert [admitted for _text, admitted in gw.started] == [False, True, True] and gw.peak == 1


# ── what the board sees ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_board_sees_the_turn_and_its_answer(monkeypatch):
    """The real turn code with a scripted agent: state and answer in the session's event stream, the row
    typed as an internal notification that names its completion, never as the owner's words."""
    import sys
    import types

    from gateway import run as gateway_run, session_events
    from hermes_cli.plugins import get_plugin_manager
    from tests.gateway.test_session_events import ToolAndStreamAgent
    gw = await _gateway(monkeypatch)
    gw.sid = gw.runner.session_store.peek_session_id(gw.key)
    gw.pr = SimpleNamespace(completion_queue=queue.Queue())
    monkeypatch.setattr(gw.runner, "_handle_message_with_agent",
                        type(gw.runner)._handle_message_with_agent.__get__(gw.runner))
    rows = []

    class Agent(ToolAndStreamAgent):
        def run_conversation(self, message, conversation_history=None, task_id=None, **kwargs):
            rows.append((kwargs.get("persist_user_display_kind"), kwargs.get("persist_user_display_metadata")))
            return super().run_conversation(message, conversation_history, task_id, **kwargs)
    module = types.ModuleType("run_agent")
    module.AIAgent = Agent
    monkeypatch.setitem(sys.modules, "run_agent", module)
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "***"})
    session_events._reset_for_tests()
    seen, manager = [], get_plugin_manager()
    manager._discovered = True
    manager._hooks.setdefault(session_events.HOOK, []).append(lambda event, **_kw: seen.append(event))
    try:
        await _tick(gw, _delegation(gw, "sub-1"))
        await async_wait_until(lambda: any(e["type"] in ("turn.done", "error") for e in seen), timeout=20,
                               what="the turn to end")
    finally:
        session_events._reset_for_tests()
    types_ = [e["type"] for e in seen]
    assert types_[:2] == ["user.message", "turn.start"] and types_[-1] == "turn.done"
    assert seen[-1]["payload"]["final_response"] == "Hello." and {e["session_id"] for e in seen} == {gw.sid}
    assert seen[0]["payload"]["internal"] is True and "injected_by" not in seen[0]["payload"]
    [(kind, metadata)] = rows
    assert kind == "internal_notification" and "client_message_id" not in metadata
    assert [json.loads(raw) for raw in metadata["notice_identities"]] == [["async_delegation", "sub-1", ""]]
