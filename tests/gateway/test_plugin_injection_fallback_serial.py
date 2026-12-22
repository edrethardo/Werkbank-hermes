"""WB-1801: a board message into a chat with no committed human message (``not_found``) still runs, on the
in-process lane, but under the session authority's FIFO rules: it starts only while the route's lane is
free, no FIFO claim may start during its start, and a human message that lands meanwhile puts it into the
durable FIFO instead. Never two turns at once, never a lost message.

Real GatewayRunner, DiscordAdapter, SessionAuthority and drain over SQLite; the agent turn is a stand-in.
"""
import asyncio
from types import SimpleNamespace

import pytest

from hermes_state_runtime import RuntimeStoreError, list_session_admissions
from tests.waiting import async_wait_until

pytestmark = pytest.mark.usefixtures("authority_cwd_in_tmp")  # symbolic profile ids are relative homes


async def _gateway(monkeypatch):
    from gateway.config import GatewayConfig, Platform, PlatformConfig
    from gateway.platforms.base import SendResult
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from gateway.session_ingress import executing_admission
    from gateway.session_results import execution_result
    from plugins.platforms.discord.adapter import DiscordAdapter

    monkeypatch.setenv("DISCORD_ALLOWED_USERS", "42")
    runner = GatewayRunner(GatewayConfig())
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="fixture-token", typing_indicator=False))

    async def send(chat_id, content, reply_to=None, metadata=None):
        return SendResult(success=True, message_id="sent")
    monkeypatch.setattr(adapter, "send", send)
    adapter.gateway_runner = runner
    runner.adapters = {Platform.DISCORD: adapter}
    authority = await initialize_session_authority(runner, profile_id="default", instance_id="owner")
    runner._wire_adapter_handlers(adapter)
    runner._running = True
    source = adapter.build_source(chat_id="42", chat_type="dm", user_id="42")
    key = runner.session_store.get_or_create_session(source).session_key  # a chat, but no human message yet
    gw = SimpleNamespace(runner=runner, adapter=adapter, authority=authority, key=key, started=[], done=[],
                         active=0, peak=0, turn_gates={}, setup_gates={}, in_setup=[])

    async def turn(event, _source, quick_key, run_generation):
        gw.started.append((event.text, executing_admission.get()))
        gw.active += 1
        gw.peak = max(gw.peak, gw.active)
        try:
            if (gate := gw.turn_gates.get(event.text)) is not None:
                await gate.wait()
            await asyncio.sleep(0.02)
        finally:
            gw.active -= 1
        gw.done.append(event.text)
        captured = execution_result.get()
        if captured is not None:
            captured["result"] = {"final_response": "ok", "messages": []}
        return "ok"
    monkeypatch.setattr(runner, "_handle_message_with_agent", turn)

    # The window between a turn's start and its claim of the running slot: many awaits in production.
    admit_event = runner._hm_admit_event

    async def slow_setup(event):
        gate = gw.setup_gates.get(event.text)
        if gate is not None and (event.internal or executing_admission.get()):
            gw.in_setup.append(event.text)
            await gate.wait()
        return await admit_event(event)
    monkeypatch.setattr(runner, "_hm_admit_event", slow_setup)

    def human(text):
        return adapter.handle_message(MessageEvent(text=text, source=adapter.build_source(
            chat_id="42", chat_type="dm", user_id="42"), message_id=text))

    def board(text):
        return asyncio.create_task(runner._dispatch_plugin_message_injection(
            session_key=key, content=text, plugin_id="werkbank", client_message_id=f"wb-{text}"))

    def rows():
        owner = authority.logical_owner(runner.session_store.peek_session_id(key))
        return [(r["payload"]["text"], r["status"], r["outcome"])
                for r in list_session_admissions(authority.db, session_id=owner, pending_only=False)]
    gw.human, gw.board, gw.rows = human, board, rows
    return gw


@pytest.mark.asyncio
async def test_first_board_message_without_a_human_message_still_runs(monkeypatch):
    gw = await _gateway(monkeypatch)
    assert await gw.board("erste") is True
    await async_wait_until(lambda: gw.done == ["erste"], what="the board turn")
    assert gw.started == [("erste", False)] and gw.rows() == []
    assert not gw.authority.in_process_starts


@pytest.mark.asyncio
async def test_human_message_during_the_fallback_start_waits_for_it(monkeypatch):
    """The human row must not be claimed while the board turn is on its way to the running slot."""
    gw = await _gateway(monkeypatch)
    gw.setup_gates["Board"] = asyncio.Event()
    board = gw.board("Board")
    await async_wait_until(lambda: gw.in_setup == ["Board"], what="the board turn to start")
    await gw.human("Mensch")
    await async_wait_until(lambda: gw.rows(), what="the human message to be admitted")
    await asyncio.sleep(0.6)  # more than one claim retry of the drain
    assert gw.started == [] and gw.rows() == [("Mensch", "queued", None)]
    gw.setup_gates["Board"].set()
    assert await board is True
    await async_wait_until(lambda: len(gw.done) == 2, timeout=15, what="both turns")
    assert gw.started == [("Board", False), ("Mensch", True)] and gw.peak == 1
    await async_wait_until(lambda: gw.rows() == [("Mensch", "terminal", "completed")], what="the human row to settle")


@pytest.mark.asyncio
async def test_human_message_between_refusal_and_fallback_takes_the_board_message_into_the_fifo(monkeypatch):
    """``not_found`` is stale once a human message was claimed: the board message must not take the slot
    that claimed turn is about to use (the human message would settle completed without ever running)."""
    gw = await _gateway(monkeypatch)
    gw.setup_gates["Mensch"] = asyncio.Event()
    admit, calls = gw.authority.admit_automation, []

    async def refused_then_overtaken(*args, **kwargs):
        calls.append(1)
        try:
            return await admit(*args, **kwargs)
        except RuntimeStoreError as exc:
            if len(calls) == 1:
                assert exc.reason == "not_found"
                await gw.human("Mensch")
                await async_wait_until(lambda: gw.in_setup == ["Mensch"], what="the human turn to be claimed")
            raise
    monkeypatch.setattr(gw.authority, "admit_automation", refused_then_overtaken)
    board = gw.board("Board")
    await async_wait_until(lambda: gw.in_setup == ["Mensch"], what="the human turn to be claimed")
    await asyncio.sleep(0.6)
    assert gw.started == []
    gw.setup_gates["Mensch"].set()
    assert await board is True
    await async_wait_until(lambda: len(gw.done) == 2, timeout=15, what="both turns")
    assert gw.started == [("Mensch", True), ("Board", True)] and gw.peak == 1
    await async_wait_until(lambda: gw.rows() == [("Mensch", "terminal", "completed"),
                                                 ("Board", "terminal", "completed")], what="both rows to settle")


@pytest.mark.asyncio
async def test_board_messages_and_a_human_message_at_once_run_one_by_one(monkeypatch):
    gw = await _gateway(monkeypatch)
    gw.turn_gates["B1"] = asyncio.Event()
    boards = [gw.board("B1")]
    await async_wait_until(lambda: gw.started == [("B1", False)], what="the first board turn")
    boards += [gw.board("B2"), gw.board("B3")]
    await gw.human("Mensch")
    await asyncio.sleep(0.6)
    assert gw.started == [("B1", False)]
    gw.turn_gates["B1"].set()
    assert await asyncio.gather(*boards) == [True, True, True]
    await async_wait_until(lambda: len(gw.done) == 4, timeout=20, what="all four turns")
    await asyncio.sleep(0.3)
    assert sorted(gw.done) == ["B1", "B2", "B3", "Mensch"] and gw.peak == 1
    assert gw.done.index("B2") < gw.done.index("B3")


@pytest.mark.asyncio
async def test_stop_drops_a_board_message_still_waiting_for_the_lane(monkeypatch):
    """As ``/stop`` clears the chat's pending slot: a waiting board message never starts after it."""
    gw = await _gateway(monkeypatch)
    gw.turn_gates["B1"] = asyncio.Event()
    first = gw.board("B1")
    await async_wait_until(lambda: gw.started == [("B1", False)], what="the first board turn")
    waiting = [gw.board("B2"), gw.board("B3")]
    await asyncio.sleep(0.1)
    gw.authority.fence_route(gw.key)
    gw.turn_gates["B1"].set()
    assert await first is True and await asyncio.gather(*waiting) == [False, False]
    assert gw.done == ["B1"] and not gw.authority.in_process_starts
