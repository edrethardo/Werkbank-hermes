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
import time
from types import SimpleNamespace

import pytest

from hermes_state_runtime import RuntimeStoreError
from tests.gateway.test_plugin_injection_fallback_serial import _gateway
from tests.waiting import async_wait_until
from tools import async_delegation as ledger

pytestmark = pytest.mark.usefixtures("authority_cwd_in_tmp")  # symbolic profile ids are relative homes


async def _chat(monkeypatch):
    """A chat the board opened: a session, no platform message. ``turns`` = (text, event) of every turn."""
    gw = await _gateway(monkeypatch)
    gw.sid = gw.runner.session_store.peek_session_id(gw.key)
    gw.pr = SimpleNamespace(completion_queue=queue.Queue())
    gw.turns = []
    stand_in = gw.runner._handle_message_with_agent

    async def turn(event, source, quick_key, run_generation):
        gw.turns.append(event)
        return await stand_in(event, source, quick_key, run_generation)
    monkeypatch.setattr(gw.runner, "_handle_message_with_agent", turn)
    return gw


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
async def test_a_start_that_never_took_the_slot_is_offered_again(monkeypatch):
    gw = await _chat(monkeypatch)
    gw.adapter.set_message_handler(lambda _event: asyncio.sleep(0))  # ends without a turn
    for _ in range(10):
        await _tick(gw, *([] if _ else [_delegation(gw, "sub-1")]))
        await async_wait_until(lambda: gw.key not in gw.adapter._active_sessions, what="the start to end")
    assert _row("sub-1") == ("pending", 0) and not gw.authority.in_process_starts
    gw.adapter.set_message_handler(gw.runner._handle_message)
    await _tick(gw)
    await _idle(gw, 1)
    assert _row("sub-1") == ("delivered", 1)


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


# ── restart between the turn's start and the acknowledgement ────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("persisted", [True, False])
async def test_restart_before_the_acknowledgement(monkeypatch, persisted):
    """*persisted*: the turn wrote its transcript row before the gateway died, so it is only booked. Without
    the row it never got to run, so it runs now. Either way the result is seen once."""
    from gateway.notice_in_process import notice_row_metadata
    gw = await _chat(monkeypatch)
    names, crashed, settle = ["sub-1", "sub-2"], [True], gw.runner._settle_durable_claim
    monkeypatch.setattr(gw.runner, "_settle_durable_claim",  # the first process dies before the booking
                        lambda *args: None if crashed[0] else settle(*args))
    await _tick(gw, *(_delegation(gw, name) for name in names))
    await _idle(gw, 1)
    crashed[0] = False
    if persisted:
        gw.authority.db.append_message(gw.sid, "user", gw.turns[0].text, display_kind="internal_notification",
                                       display_metadata=notice_row_metadata(gw.turns[0]))
    assert [_row(name)[0] for name in names] == ["pending", "pending"]
    # The next process: nothing remembered, the dead one's claims expired.
    gw.runner._completion_deliveries_delivered.clear()
    with ledger._DB_LOCK, ledger._transaction() as conn:
        conn.execute("UPDATE async_delegations SET delivery_claimed_at=0")
    second = []

    async def turn(event, *_args):
        second.append(event)
        return "ok"
    monkeypatch.setattr(gw.runner, "_handle_message_with_agent", turn)
    ledger.restore_undelivered_completions(gw.pr.completion_queue)
    await _tick(gw)
    await async_wait_until(lambda: [_row(name)[0] for name in names] == ["delivered"] * 2, what="the booking")
    assert len(second) == (0 if persisted else 1)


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
