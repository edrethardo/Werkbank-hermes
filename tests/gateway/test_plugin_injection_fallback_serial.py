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

    def rows_after_stop():
        from hermes_state import SessionDB
        from hermes_constants import get_hermes_home
        db = SessionDB(db_path=get_hermes_home() / "state.db")
        try:
            return [r["payload"]["text"] for r in list_session_admissions(
                db, session_id=runner.session_store.peek_session_id(key), pending_only=False)]
        finally:
            db.close()
    gw.human, gw.board, gw.rows, gw.rows_after_stop = human, board, rows, rows_after_stop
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


# ── accepted messages are never lost silently ───────────────────────────────────────────────


@pytest.fixture
def events():
    """What a subscribed plugin sees; every event as a dict."""
    from gateway import session_events
    from hermes_cli.plugins import get_plugin_manager
    session_events._reset_for_tests()
    seen = []
    manager = get_plugin_manager()
    manager._discovered = True
    manager._hooks.setdefault(session_events.HOOK, []).append(lambda event, **_kw: seen.append(event))

    def of(type_):
        assert session_events.wait_idle(5.0)
        return [(e["id"], e["payload"].get("delivery") or e["payload"].get("reason"))
                for e in seen if e["type"] == type_]
    yield of
    session_events._reset_for_tests()


async def _one_running_two_waiting(gw):
    gw.turn_gates["B1"] = asyncio.Event()
    first = gw.board("B1")
    await async_wait_until(lambda: gw.started == [("B1", False)], what="the first board turn")
    waiting = [gw.board("B2"), gw.board("B3")]
    await asyncio.sleep(0.4)  # B2 polls the lane, B3 waits behind it
    return first, waiting


@pytest.mark.asyncio
async def test_stop_ends_the_turn_and_leaves_waiting_board_messages_waiting(monkeypatch, events):
    gw = await _gateway(monkeypatch)
    first, waiting = await _one_running_two_waiting(gw)
    await gw.human("/stop")
    assert await first is True
    assert await asyncio.wait_for(asyncio.gather(*waiting), 15) == [True, True]
    await async_wait_until(lambda: gw.done == ["B2", "B3"], timeout=15, what="the waiting messages to run")
    assert gw.peak == 1 and not gw.authority.in_process_starts
    assert events("user.dropped") == []


@pytest.mark.asyncio
async def test_new_drops_waiting_board_messages_and_says_so(monkeypatch, events):
    from gateway.platforms.event import MessageEvent
    gw = await _gateway(monkeypatch)
    first, waiting = await _one_running_two_waiting(gw)
    source = gw.adapter.build_source(chat_id="42", chat_type="dm", user_id="42")
    await gw.runner._handle_reset_command(MessageEvent(text="/new", source=source))
    gw.turn_gates["B1"].set()
    assert await first is True and await asyncio.gather(*waiting) == [False, False]
    await asyncio.sleep(0.4)
    assert gw.done == ["B1"] and not gw.authority.in_process_starts
    assert events("user.dropped") == [("wb-B2", "reset"), ("wb-B3", "reset")]


@pytest.mark.asyncio
@pytest.mark.parametrize("noticed", [True, False])
async def test_gateway_stop_keeps_waiting_board_messages_for_the_next_start(monkeypatch, events, noticed):
    """*noticed*: the waiting dispatch sees the drain itself; else the teardown takes the register."""
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner
    from gateway.shutdown_flush import _get_flush_dir, recover_gateway_pending
    gw = await _gateway(monkeypatch)
    first, waiting = await _one_running_two_waiting(gw)
    if noticed:
        gw.runner._running, gw.runner._draining = False, True
        gw.turn_gates["B1"].set()
        await asyncio.gather(first, *waiting)
    else:
        await asyncio.wait_for(gw.runner.stop(), 60)
        await asyncio.wait_for(asyncio.gather(first, *waiting, return_exceptions=True), 15)
    assert "B2" not in gw.done and "B3" not in gw.done and gw.rows_after_stop() == []
    assert len(list(_get_flush_dir().glob("*.json"))) == 2
    assert events("user.dropped") == []

    restarted = GatewayRunner(GatewayConfig())
    assert recover_gateway_pending(restarted) == 2
    assert recover_gateway_pending(restarted) == 0 and list(_get_flush_dir().glob("*.json")) == []
    sid, db = restarted.session_store.resolve_session_id_for_key(gw.key)
    rows = [(r["content"], (r.get("display_metadata") or {}).get("client_message_id"))
            for r in db.get_messages(sid) if r["role"] == "user"]
    assert rows == [("B2", "wb-B2"), ("B3", "wb-B3")]


@pytest.mark.asyncio
async def test_a_message_admitted_to_the_fifo_is_not_spooled_as_well(monkeypatch):
    from gateway.shutdown_flush import _get_flush_dir
    gw = await _gateway(monkeypatch)
    await gw.human("Mensch")
    await async_wait_until(lambda: gw.done == ["Mensch"], what="the human turn")
    gw.turn_gates["Board"] = asyncio.Event()
    assert await gw.board("Board") is True
    assert gw.runner._spool_accepted() == 0 and list(_get_flush_dir().glob("*.json")) == []
    gw.turn_gates["Board"].set()
    await async_wait_until(lambda: gw.done == ["Mensch", "Board"], what="the board turn")


@pytest.mark.asyncio
async def test_a_start_the_adapter_gave_up_frees_the_lane_and_is_reported(monkeypatch, events):
    gw = await _gateway(monkeypatch)
    gw.setup_gates["Board"] = asyncio.Event()
    board = gw.board("Board")
    await async_wait_until(lambda: gw.in_setup == ["Board"], what="the board turn to start")
    task = gw.adapter._session_tasks.pop(gw.key)
    assert await asyncio.wait_for(board, 5) is False
    assert not gw.authority.in_process_starts and not gw.runner._plugin_message_turns
    assert events("user.dropped") == [("wb-Board", "not_started")]
    task.cancel()


@pytest.mark.asyncio
async def test_a_hung_start_ends_at_the_limit_and_the_chat_goes_on(monkeypatch, events, caplog):
    from gateway import run_plugin_injection
    monkeypatch.setattr(run_plugin_injection, "_START_LIMIT_S", 0.3, raising=False)
    gw = await _gateway(monkeypatch)
    gw.setup_gates["Board"] = asyncio.Event()
    board = gw.board("Board")
    await async_wait_until(lambda: gw.in_setup == ["Board"], what="the board turn to start")
    await gw.human("Mensch")
    assert await asyncio.wait_for(board, 5) is False
    assert "still not started" in caplog.text
    assert not gw.authority.in_process_starts and events("user.dropped") == [("wb-Board", "start_timeout")]
    await async_wait_until(lambda: gw.done == ["Mensch"], timeout=15, what="the human turn")
    gw.setup_gates["Board"].set()
    await asyncio.sleep(0.2)
    assert gw.done == ["Mensch"]  # the cancelled start never runs after its sender was told


@pytest.mark.asyncio
async def test_a_waiting_message_is_announced_once(monkeypatch, events):
    """``eingereiht`` at its first wait, on whichever lane it then runs no second ``user.message``."""
    gw = await _gateway(monkeypatch)
    first, waiting = await _one_running_two_waiting(gw)
    assert sorted(events("user.message")) == [("wb-B1", "turn"), ("wb-B2", "eingereiht"), ("wb-B3", "eingereiht")]
    await gw.human("Mensch")  # B2 and B3 now take the durable FIFO
    gw.turn_gates["B1"].set()
    await asyncio.gather(first, *waiting)
    await async_wait_until(lambda: len(gw.done) == 4, timeout=20, what="all four turns")
    ids = [id_ for id_, _delivery in events("user.message")]
    assert sorted(ids) == ["Mensch", "wb-B1", "wb-B2", "wb-B3"]


@pytest.mark.asyncio
async def test_a_message_that_starts_at_once_is_only_announced_as_a_turn(monkeypatch, events):
    gw = await _gateway(monkeypatch)
    assert await gw.board("sofort") is True
    await async_wait_until(lambda: gw.done == ["sofort"], what="the board turn")
    assert events("user.message") == [("wb-sofort", "turn")]
