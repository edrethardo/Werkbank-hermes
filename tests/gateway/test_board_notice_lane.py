"""WB-1845: a board notice (subchat request / handover) at the real gateway core.

A chat whose owner only writes through the board holds no platform message: the origin route refuses it
(that is why a new subchat's start falls back to the session key), the keyed route runs the notice as
ONE internal turn of the plugin, behind the turn that is running, never as the owner's message.

Real GatewayRunner, DiscordAdapter and SessionAuthority over SQLite; the agent turn is a stand-in.
"""
import asyncio

import pytest

from tests.gateway.test_plugin_injection_fallback_serial import _gateway
from tests.waiting import async_wait_until

pytestmark = pytest.mark.usefixtures("authority_cwd_in_tmp")  # symbolic profile ids are relative homes
PLUGIN = "platforms/werkbank"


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
