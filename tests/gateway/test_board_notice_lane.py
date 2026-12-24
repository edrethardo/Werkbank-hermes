"""WB-1845: a board notice (subchat request / handover) at the real gateway core.

A chat whose owner only writes through the board holds no platform message: the origin route refuses it
(that is why a new subchat's start falls back to the session key), the keyed route runs the notice as
ONE internal turn of the plugin, behind the turn that is running, never as the owner's message.

Real GatewayRunner, DiscordAdapter and SessionAuthority over SQLite; the agent turn is a stand-in.
"""
import asyncio

import pytest

from tests.gateway.test_notice_without_platform_message import _chat, _delegation, _idle, _row, _tick
from tests.gateway.test_plugin_injection_fallback_serial import _gateway
from tests.waiting import async_wait_until

pytestmark = pytest.mark.usefixtures("authority_cwd_in_tmp")  # symbolic profile ids are relative homes
PLUGIN = "platforms/werkbank"
NOTICE = "[Werkbank · Übergabe]"


def _notice(gw, text=NOTICE):
    """What ``host.notify`` ends in: by session key, without a client message id."""
    return asyncio.create_task(gw.runner._dispatch_plugin_message_injection(
        session_key=gw.key, content=text, plugin_id=PLUGIN))


async def _finished(gw, turns):
    """*turns* ran, one at a time, and nothing more follows."""
    await _idle(gw, turns)
    await _tick(gw)
    await asyncio.sleep(0.6)  # more than one look at the lane
    assert len(gw.entered) == len(gw.done) == turns and gw.peak == 1
    assert not gw.runner._accepted_plugin_messages and not gw.authority.in_process_starts
    assert gw.pr.completion_queue.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [False, True], ids=["idle chat", "running turn"])
@pytest.mark.parametrize("first", ["notice", "completion"])
async def test_a_notice_and_a_finished_subagent_at_once_run_once_each(monkeypatch, busy, first):
    gw = await _chat(monkeypatch)
    if busy:
        gw.turn_gates["Board"] = asyncio.Event()
        assert await gw.board("Board") is True
        await async_wait_until(lambda: gw.started == [("Board", False)], what="the board turn")
    evt = _delegation(gw, "sub-1")
    if first == "notice":
        notice = _notice(gw)
        tick = asyncio.create_task(_tick(gw, evt))
    else:
        tick = asyncio.create_task(_tick(gw, evt))
        notice = _notice(gw)
    await tick
    if busy:
        await asyncio.sleep(0.6)
        assert len(gw.entered) == 1 and not notice.done()  # both wait for the running turn
        assert _row("sub-1") == ("pending", 0)
        gw.turn_gates["Board"].set()
    assert await asyncio.wait_for(notice, 15) is True

    async def offered_until_delivered():
        while _row("sub-1")[0] != "delivered":
            await _tick(gw)
            await asyncio.sleep(0.05)
    await asyncio.wait_for(offered_until_delivered(), 15)
    await _finished(gw, 2 + busy)
    texts = [event.text for event in gw.turns]
    assert texts.count(NOTICE) == 1 and sum("sub-1" in text for text in texts) == 1
    assert _row("sub-1") == ("delivered", 1)  # the wait cost the completion no attempt


@pytest.mark.asyncio
async def test_a_notice_reaches_a_chat_without_a_platform_message(monkeypatch):
    """From the plugin server's thread, as the endpoint sends it; two of them keep their order."""
    from gateway.run_plugin_injection import client_message_metadata
    from hermes_constants import get_hermes_home
    gw = await _chat(monkeypatch)
    gw.runner._gateway_loop, home = asyncio.get_running_loop(), get_hermes_home()

    def send(text):
        return gw.runner._schedule_plugin_message_injection(
            content=text, plugin_id=PLUGIN, session_key=gw.key, plugin_home=home)
    assert await asyncio.to_thread(send, "eins") is True and await asyncio.to_thread(send, "zwei") is True
    await _finished(gw, 2)
    assert gw.done == ["eins", "zwei"] and gw.rows() == []
    assert [client_message_metadata(event) for event in gw.turns] == [{"hermes_plugin_id": PLUGIN}] * 2


@pytest.fixture
def quick_retries(monkeypatch):
    from gateway import run_plugin_injection
    monkeypatch.setattr(run_plugin_injection, "_START_RETRY_S", 0.05)
    monkeypatch.setattr(run_plugin_injection, "_START_LIMIT_S", 0.2)


def _failing_starts(gw, monkeypatch, kind, times):
    """The first *times* starts end before the turn holds the slot; the list of all starts."""
    starts, admit_event, handle = [], gw.runner._hm_admit_event, gw.adapter.handle_message

    async def setup(event):
        if kind != "raises":
            starts.append(event)
            if len(starts) <= times:
                if kind == "hangs":
                    await asyncio.sleep(60)
                raise RuntimeError("setup failed")
        return await admit_event(event)

    async def handle_message(event):
        starts.append(event)
        if len(starts) <= times:
            raise RuntimeError("adapter failed")
        return await handle(event)
    monkeypatch.setattr(gw.runner, "_hm_admit_event", setup)
    if kind == "raises":
        monkeypatch.setattr(gw.adapter, "handle_message", handle_message)
    return starts


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["ends", "hangs", "raises"])
async def test_a_notice_whose_start_fails_is_started_again_and_runs_once(monkeypatch, quick_retries, kind):
    gw = await _chat(monkeypatch)
    starts = _failing_starts(gw, monkeypatch, kind, 2)
    assert await asyncio.wait_for(_notice(gw), 15) is True
    await _finished(gw, 1)
    assert len(starts) == 3 and gw.done == [NOTICE]


@pytest.mark.asyncio
async def test_a_line_without_any_id_whose_starts_all_fail_is_kept_for_the_next_gateway_start(monkeypatch, quick_retries):
    """No id, so no drop could name it to its plugin: not lost, not run, never shown as the owner's words.
    (A board notice has its ``notice_id`` and is dropped: ``test_board_notice_literal``.)"""
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner
    from gateway.shutdown_flush import _get_flush_dir, recover_gateway_pending
    from plugins.platforms.werkbank import snapshot
    gw = await _chat(monkeypatch)
    starts = _failing_starts(gw, monkeypatch, "ends", 99)
    assert await asyncio.wait_for(_notice(gw), 15) is False
    assert len(starts) == 3 and gw.entered == [] and not gw.runner._accepted_plugin_messages
    assert not gw.authority.in_process_starts and len(list(_get_flush_dir().glob("*.json"))) == 1

    restarted = GatewayRunner(GatewayConfig())
    assert recover_gateway_pending(restarted) == 1 and recover_gateway_pending(restarted) == 0
    sid, db = restarted.session_store.resolve_session_id_for_key(gw.key)
    [row] = [r for r in db.get_messages(sid) if r["role"] == "user"]
    [item] = snapshot.message_items(row)
    assert (item["role"], item["herkunft"], item["text"]) == ("system", PLUGIN, NOTICE)


@pytest.mark.asyncio
async def test_a_start_given_up_on_that_runs_after_all_is_not_repeated(monkeypatch, quick_retries):
    from gateway import run_plugin_injection
    monkeypatch.setattr(run_plugin_injection, "_START_LIMIT_S", 60)
    gw = await _chat(monkeypatch)
    gw.setup_gates[NOTICE] = asyncio.Event()
    notice = _notice(gw)
    await async_wait_until(lambda: gw.in_setup == [NOTICE], what="the start")
    task = gw.adapter._session_tasks.pop(gw.key)  # the adapter forgot the task, its setup goes on
    await asyncio.sleep(0.4)
    assert not notice.done() and gw.in_setup == [NOTICE]
    gw.setup_gates[NOTICE].set()
    assert await asyncio.wait_for(notice, 15) is True
    await task
    await asyncio.sleep(0.6)  # the forgotten task leaves the adapter's guard behind: no ``_finished`` here
    assert gw.in_setup == gw.done == [NOTICE] and not gw.runner._accepted_plugin_messages


@pytest.mark.asyncio
async def test_new_between_two_starts_drops_the_notice(monkeypatch, quick_retries):
    from gateway import run_plugin_injection
    from gateway.platforms.event import MessageEvent
    from gateway.shutdown_flush import _get_flush_dir
    monkeypatch.setattr(run_plugin_injection, "_START_RETRY_S", 0.5)
    gw = await _chat(monkeypatch)
    starts = _failing_starts(gw, monkeypatch, "raises", 1)
    notice = _notice(gw)
    await async_wait_until(lambda: starts, what="the first start")
    await asyncio.sleep(0.1)
    source = gw.adapter.build_source(chat_id="42", chat_type="dm", user_id="42")
    await gw.runner._handle_reset_command(MessageEvent(text="/new", source=source))
    assert await asyncio.wait_for(notice, 15) is False
    assert len(starts) == 1 and gw.entered == [] and list(_get_flush_dir().glob("*.json")) == []


@pytest.mark.asyncio
async def test_a_notice_waits_at_the_session_cap(monkeypatch, quick_retries):
    gw = await _chat(monkeypatch)
    full = ["full"]
    monkeypatch.setattr(gw.runner, "_active_session_limit_message", lambda _route: full[0])
    notice = _notice(gw)
    await asyncio.sleep(0.8)
    assert not notice.done() and gw.entered == []
    full[0] = None
    assert await asyncio.wait_for(notice, 15) is True
    await _finished(gw, 1)


@pytest.mark.asyncio
async def test_a_line_without_any_id_at_a_lasting_session_cap_is_kept_and_frees_the_chat(monkeypatch, quick_retries):
    from gateway import run_plugin_injection
    from gateway.shutdown_flush import _get_flush_dir
    monkeypatch.setattr(run_plugin_injection, "_CAP_WAIT_LIMIT_S", 0.5, raising=False)
    gw = await _chat(monkeypatch)
    monkeypatch.setattr(gw.runner, "_active_session_limit_message", lambda _route: "full")
    assert await asyncio.wait_for(_notice(gw), 5) is False
    assert gw.entered == [] and not gw.runner._accepted_plugin_messages
    assert len(list(_get_flush_dir().glob("*.json"))) == 1


@pytest.mark.asyncio
async def test_a_notice_waits_for_the_running_turn_and_stays_the_plugins_own(monkeypatch):
    from gateway.run_plugin_injection import injecting_plugin

    gw = await _gateway(monkeypatch)
    events = []
    stand_in = gw.runner._handle_message_with_agent

    async def turn(event, source, quick_key, run_generation):
        events.append(event)
        return await stand_in(event, source, quick_key, run_generation)
    monkeypatch.setattr(gw.runner, "_handle_message_with_agent", turn)

    gw.turn_gates["Board"] = asyncio.Event()
    assert await gw.board("Board") is True
    await async_wait_until(lambda: gw.started == [("Board", False)], what="the board turn")
    notice = asyncio.create_task(gw.runner._dispatch_plugin_message_injection(
        session_key=gw.key, content="[Werkbank · Übergabe]", plugin_id=PLUGIN))
    await asyncio.sleep(0.6)
    assert len(events) == 1 and not notice.done()          # one turn at a time
    gw.turn_gates["Board"].set()
    assert await notice is True
    await async_wait_until(lambda: gw.done == ["Board", "[Werkbank · Übergabe]"], timeout=15, what="the notice")
    assert gw.peak == 1
    event = events[1]
    assert event.internal is True and injecting_plugin(event) == PLUGIN
    assert "client_message_id" not in event.metadata


@pytest.mark.asyncio
async def test_the_origin_of_a_chat_without_a_human_message_is_refused(monkeypatch):
    from hermes_constants import get_hermes_home

    gw = await _gateway(monkeypatch)
    source = gw.runner.session_store.lookup_by_session_key(gw.key).origin
    assert gw.runner._plugin_origin_admissible(source, plugin_home=get_hermes_home(), plugin_id=PLUGIN) is False
    assert gw.runner._plugin_session_key_admissible(gw.key, plugin_home=get_hermes_home(), plugin_id=PLUGIN) is True
