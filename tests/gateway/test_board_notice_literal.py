"""WB-1845 review: a board notice (subchat request / handover) carries another agent's text. Nothing in it is
resolved on the way into the session: no ``@`` reference, no command, no skill, no ``MEDIA:`` file. And when
such a notice is dropped, the board learns which one.

The whole way is real, HTTP endpoint of the ``werkbank`` plugin → ``PluginContext.inject_message`` →
GatewayRunner, DiscordAdapter and SessionAuthority over SQLite → ``_prepare_inbound_message_text``; only the
agent turn is a stand-in.
"""
import asyncio
import os
import subprocess
from types import SimpleNamespace

import pytest

from tests.gateway.test_board_notice_lane import _failing_starts, quick_retries  # noqa: F401
from tests.gateway.test_notice_without_platform_message import _chat
from tests.waiting import async_wait_until

pytestmark = pytest.mark.usefixtures("authority_cwd_in_tmp")  # symbolic profile ids are relative homes
PLUGIN, SC = "platforms/werkbank", "sc_0123456789ab"
MARK = "INHALT-DER-DATEI"
REFERENCES = ["@file:notiz.txt", "@file:`notiz.txt`:1-2", "@folder:unter", "@url:https://example.invalid/x", "@diff",
              "@staged", "@git:1", "@wbtest:etwas"]


class _Context:
    """The plugin's own context, with the real ``inject_message`` in front of the live runner."""
    from hermes_cli.plugins_context import PluginContext
    inject_message = PluginContext.inject_message
    plugin_id = PLUGIN

    def __init__(self, runner):
        from hermes_constants import get_hermes_home
        schedule = runner._schedule_plugin_message_injection
        self._manager = SimpleNamespace(
            _cli_ref=None, has_tui_message_injector=False, has_gateway_message_injector=True,
            home_path=get_hermes_home(), _gateway_message_injector=(runner, schedule),
            inject_gateway_message=lambda **kw: schedule(**kw))

    def _gateway_injection_allowed(self):
        return True


@pytest.fixture
def board(tmp_path):
    """``board(gw)`` → ``.post(kind=…, text=…, notice_id=…)``: the endpoint as the board calls it."""
    from tests.plugins.platforms.werkbank import werkbank_testkit as kit
    servers = []

    def start(gw):
        from plugins.platforms.werkbank.host import GatewayHost
        from hermes_constants import get_hermes_home
        gw.runner._gateway_loop = asyncio.get_running_loop()
        srv = kit.running_server(tmp_path / "plugin", GatewayHost(_Context(gw.runner), get_hermes_home()))
        servers.append(srv)
        srv.buffers.watch(gw.key, gw.sid, "discord")

        async def post(kind="subchat_handover", text="Fertig.", notice_id="uebergabe-1", name="Demos"):
            return await asyncio.to_thread(kit.call, srv.port, "POST", kit.session_path("notice", key=gw.key), srv.key,
                                           {"notice_id": notice_id, "kind": kind, "subchat": SC, "name": name, "text": text})

        async def lost():
            """``dropped_notices`` as the board's chat list reads it."""
            status, body = await asyncio.to_thread(kit.call, srv.port, "GET", kit.session_path("kurz", key=gw.key), srv.key)
            assert status == 200, body
            return body["dropped_notices"]
        return SimpleNamespace(post=post, lost=lost, buffers=srv.buffers)
    (tmp_path / "plugin").mkdir()
    yield start
    for srv in servers:
        srv.server.stop()


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """A session workspace in which every kind of reference WOULD load something."""
    from agent import context_references as refs
    from gateway import run as gateway_run
    root = tmp_path / "arbeit"
    (root / "unter").mkdir(parents=True)
    (root / "notiz.txt").write_text(f"{MARK}\nzwei\n", encoding="utf-8")
    git = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "notiz.txt"], check=True)
    subprocess.run([*git, "commit", "-qm", "eins"], check=True)
    (root / "notiz.txt").write_text(f"{MARK}\ndrei\n", encoding="utf-8")
    monkeypatch.setenv("TERMINAL_CWD", str(root))
    monkeypatch.setattr(gateway_run, "_resolve_gateway_model", lambda cfg=None: "openai/gpt-4.1-mini")
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {
        "provider": "openai", "api_key": "k", "base_url": "https://api.openai.com/v1", "api_mode": "chat_completions"})
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: {
        "model": {"default": "openai/gpt-4.1-mini", "context_length": 128000}})
    asked = []

    class Provider(refs.ContextReferenceProvider):
        prefix = "wbtest"

        async def autocomplete(self, query, *, limit=10):
            return []

        async def expand(self, target):
            asked.append(target)
            return MARK
    monkeypatch.setattr(refs, "_context_reference_providers", {"wbtest": Provider()})

    async def fetched(url, *, url_fetcher=None):
        asked.append(url)
        return MARK
    monkeypatch.setattr(refs, "_fetch_url_content", fetched)
    return asked


async def _prepared(gw, event):
    return await gw.runner._prepare_inbound_message_text(event=event, source=event.source, history=[],
                                                         session_key=gw.key)


async def _turns(gw, count):
    await async_wait_until(lambda: len(gw.done) == count, timeout=15, what=f"{count} turns")


async def _human_first(gw):
    """A platform message is committed: from now on a notice takes the durable FIFO."""
    await gw.human("Mensch")
    await _turns(gw, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("lane", ["in process", "fifo"])
@pytest.mark.parametrize("kind", ["subchat_handover", "subchat_request"])
async def test_no_reference_in_a_notice_is_resolved(monkeypatch, board, workspace, lane, kind):
    gw = await _chat(monkeypatch)
    before = lane == "fifo"
    if before:
        await _human_first(gw)
    post = board(gw).post
    text = "Bericht\n" + "\n".join(REFERENCES)
    assert (await post(kind=kind, text=text, name="@file:notiz.txt"))[0] == 200
    await _turns(gw, 1 + before)
    event, (_text, executed) = gw.turns[-1], gw.started[-1]
    assert executed is before  # the lane this case is about
    prepared = await _prepared(gw, event)
    assert prepared == event.text and text in prepared
    assert workspace == [] and MARK not in prepared and "Attached Context" not in prepared


@pytest.mark.asyncio
async def test_the_owners_board_message_still_resolves_its_references(monkeypatch, workspace):
    """The other half: only notices are literal, the same text with a client id is the owner's."""
    gw = await _chat(monkeypatch)
    assert await gw.board("Sieh @file:notiz.txt an") is True
    await _turns(gw, 1)
    prepared = await _prepared(gw, gw.turns[0])
    assert MARK in prepared and "Attached Context" in prepared


@pytest.mark.asyncio
@pytest.mark.parametrize("lane", ["in process", "fifo"])
async def test_no_command_skill_or_media_tag_in_a_notice_acts(monkeypatch, workspace, lane):
    """The frame starts with ``[``; the core does not rely on it."""
    from gateway import run_plugin_injection
    gw = await _chat(monkeypatch)
    before = lane == "fifo"
    if before:
        await _human_first(gw)
    text = "/new\n/stop\nMEDIA:/etc/hostname\n![bild](https://example.invalid/x.png) https://example.invalid/"
    assert await gw.runner._dispatch_plugin_message_injection(
        session_key=gw.key, content=text, plugin_id=PLUGIN, notice_id="uebergabe-1") is True
    await _turns(gw, 1 + before)
    event = gw.turns[-1]
    assert run_plugin_injection.board_notice_id(event) == "uebergabe-1"
    assert event.is_command() is False and event.get_command() is None and not event.media_urls
    assert await _prepared(gw, event) == event.text == text
    assert gw.runner.session_store.peek_session_id(gw.key) == gw.sid  # no /new


@pytest.mark.asyncio
async def test_a_managed_worker_gets_a_notice_as_it_was_committed(workspace):
    """The worker route has its own expansion (``managed_turn_text``)."""
    from gateway.session_context_refs import managed_turn_text
    policy = SimpleNamespace(config=lambda _a: {"model": {"context_length": 128000}}, current_model=lambda _a: "m",
                             base_url="", provider="openai", cwd=os.environ["TERMINAL_CWD"],
                             ignore_user_config=False)

    def row(**plugin):
        return {"payload": {"text": "Sieh @file:notiz.txt an", "local_automation_v1": {"plugin": {"id": PLUGIN, **plugin}}}}
    assert await managed_turn_text(None, row(notice_id="uebergabe-1"), policy) == (None, None)
    text, refusal = await managed_turn_text(None, row(client_message_id="wb-1"), policy)
    assert refusal is None and MARK in text


def test_a_notice_goes_to_the_gateway_or_nowhere():
    """The REPL and a TUI host expand what they are given and have no notion of a notice."""
    from hermes_cli.plugins_injection import inject_plugin_message
    seen = []

    def ctx(cli=None, tui=False):
        return SimpleNamespace(plugin_id=PLUGIN, _gateway_injection_allowed=lambda: True, _manager=SimpleNamespace(
            _cli_ref=cli, has_tui_message_injector=tui, has_gateway_message_injector=True, home_path=None,
            inject_tui_message=lambda **kw: seen.append("tui") or True,
            inject_gateway_message=lambda **kw: seen.append(kw.get("notice_id")) or True))
    cli = SimpleNamespace(_agent_running=False, _pending_input=SimpleNamespace(put=lambda msg: seen.append("cli")))
    assert inject_plugin_message(ctx(tui=True), "x", "user", session_key="k", origin=None, notice_id="n-1") is True
    assert seen == ["n-1"]
    for context, extra in ((ctx(cli=cli), {}), (ctx(), {"client_message_id": "wb-1"}), (ctx(), {"as_command": True}),
                           (ctx(), {"notice_id": "a\nb"}), (ctx(), {"notice_id": ""})):
        assert inject_plugin_message(context, "x", "user", session_key="k", origin=None,
                                     **{"notice_id": "n-1", **extra}) is False
    assert inject_plugin_message(ctx(), "x", "user", session_key=None, origin={"platform": "x"}, notice_id="n") is False
    assert seen == ["n-1"]


@pytest.fixture
def dropped():
    """The payload and id of every ``user.dropped`` a subscribed plugin sees."""
    from gateway import session_events
    from hermes_cli.plugins import get_plugin_manager
    session_events._reset_for_tests()
    seen, manager = [], get_plugin_manager()
    manager._discovered = True
    manager._hooks.setdefault(session_events.HOOK, []).append(lambda event, **_kw: seen.append(event))

    def read():
        assert session_events.wait_idle(5.0)
        return [(e["id"], e["origin"], e["payload"]) for e in seen if e["type"] == "user.dropped"]
    yield read
    session_events._reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize("lane", ["in process", "fifo"])
async def test_new_names_the_waiting_notice_it_drops(monkeypatch, dropped, lane):
    """The id stays out of ``id`` / ``client_message_id``: a chat would draw it as a message of the owner."""
    from gateway.platforms.event import MessageEvent
    gw = await _chat(monkeypatch)
    if lane == "fifo":
        await _human_first(gw)
    gw.turn_gates["Board"] = asyncio.Event()
    board = gw.board("Board")
    await async_wait_until(lambda: gw.started and gw.started[-1][0] == "Board", what="the board turn")
    notice = asyncio.create_task(gw.runner._dispatch_plugin_message_injection(
        session_key=gw.key, content="[Werkbank · Übergabe]", plugin_id=PLUGIN, notice_id="uebergabe-1"))
    await asyncio.sleep(0.5)
    source = gw.adapter.build_source(chat_id="42", chat_type="dm", user_id="42")
    await gw.runner._handle_reset_command(MessageEvent(text="/new", source=source))
    gw.turn_gates["Board"].set()
    await board
    assert await asyncio.wait_for(notice, 15) is (lane == "fifo")  # the FIFO had already taken it
    await asyncio.sleep(0.4)
    assert "[Werkbank · Übergabe]" not in gw.done
    assert dropped() == [(None, PLUGIN, {"client_message_id": None, "notice_id": "uebergabe-1", "reason": "reset"})]


def _lost(reason):
    return (None, PLUGIN, {"client_message_id": None, "notice_id": "uebergabe-1", "reason": reason})


def _spooled():
    from gateway.shutdown_flush import _get_flush_dir
    return list(_get_flush_dir().glob("*.json"))


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, reason", [("ends", "not_started"), ("hangs", "start_timeout"), ("raises", "error")])
async def test_a_notice_whose_starts_all_fail_is_named_to_the_board_and_not_kept(  # noqa: F811
        monkeypatch, board, dropped, quick_retries, kind, reason):
    """The board opens its request again, so nothing may lie on disk as well; the same id sent again runs once."""
    from gateway import session_events
    from hermes_cli.plugins import get_plugin_manager
    gw = await _chat(monkeypatch)
    starts = _failing_starts(gw, monkeypatch, kind, 3)
    page = board(gw)
    get_plugin_manager()._hooks[session_events.HOOK].append(lambda event, **_kw: page.buffers.on_event(event))
    assert (await page.post())[0] == 200
    await async_wait_until(lambda: len(starts) == 3 and not gw.runner._accepted_plugin_messages, timeout=15,
                           what="three failed starts")
    assert dropped() == [_lost(reason)] and _spooled() == [] and gw.entered == []
    assert await page.lost() == ["uebergabe-1"]

    assert (await page.post())[0] == 200
    await _turns(gw, 1)
    await asyncio.sleep(0.6)
    assert len(gw.entered) == 1 and len(starts) == 4 and _spooled() == []
    assert dropped() == [_lost(reason)] and await page.lost() == []


@pytest.mark.asyncio
async def test_a_notice_waiting_when_the_gateway_stops_is_kept_and_not_named(monkeypatch, dropped, quick_retries):  # noqa: F811
    """Never both: what the next start shows in the chat is not reported lost."""
    gw = await _chat(monkeypatch)
    starts = _failing_starts(gw, monkeypatch, "raises", 99)
    notice = asyncio.create_task(gw.runner._dispatch_plugin_message_injection(
        session_key=gw.key, content="[Werkbank · Übergabe]", plugin_id=PLUGIN, notice_id="uebergabe-1"))
    await async_wait_until(lambda: starts, what="the first start")
    gw.runner._draining = True
    assert await asyncio.wait_for(notice, 15) is False
    assert dropped() == [] and len(_spooled()) == 1


@pytest.mark.asyncio
async def test_a_notice_at_a_lasting_session_cap_is_dropped_and_frees_the_owners_message(monkeypatch, dropped):
    """It holds the chat's order while it waits: the owner's own message must not wait behind it for good."""
    from gateway import run_plugin_injection
    monkeypatch.setattr(run_plugin_injection, "_CAP_WAIT_LIMIT_S", 0.5, raising=False)
    gw = await _chat(monkeypatch)
    monkeypatch.setattr(gw.runner, "_active_session_limit_message", lambda _route: "full")
    notice = asyncio.create_task(gw.runner._dispatch_plugin_message_injection(
        session_key=gw.key, content="[Werkbank · Übergabe]", plugin_id=PLUGIN, notice_id="uebergabe-1"))
    await asyncio.sleep(0.1)
    owner = gw.board("Owner")
    assert await asyncio.wait_for(notice, 5) is False
    assert await asyncio.wait_for(owner, 5) is False  # its turn came, and the cap refused it as before
    assert [(id_, payload["reason"]) for id_, _origin, payload in dropped()] == [
        (None, "session_limit"), ("wb-Owner", "not_started")]
    assert _spooled() == [] and gw.entered == []


@pytest.mark.asyncio
async def test_new_names_a_notice_admitted_as_a_local_sessions_input(monkeypatch, dropped):
    """The row of a local session keeps its plugin in ``local_automation_v1``, not in ``native_text_v1``."""
    from gateway.session_automation import move_route_wakes
    from hermes_state_runtime import admit_session_input, list_session_admissions
    gw = await _chat(monkeypatch)
    gw.turn_gates["Mensch"] = asyncio.Event()
    await gw.human("Mensch")
    await async_wait_until(lambda: gw.started == [("Mensch", True)], what="the turn the notice waits behind")
    owner, identity = gw.authority.logical_owner(gw.sid), '["plugin","x"]'
    admit_session_input(gw.authority.db, epoch=gw.authority.epoch, principal_id="automation:" + gw.key,
                        session_id=owner, request_id=identity, payload={
                            "text": "[Werkbank · Übergabe]", "local_automation_v1": {
                                "identity": identity, "owner": owner, "target": owner, "route": gw.key,
                                "plugin": {"id": PLUGIN, "notice_id": "uebergabe-1"}}})
    await gw.runner.async_session_store.reset_session(gw.key)
    await move_route_wakes(gw.runner, gw.key, gw.sid)
    assert dropped() == [_lost("reset")]
    rows = list_session_admissions(gw.authority.db, session_id=owner)
    assert [row["payload"]["text"] for row in rows if row["status"] == "queued"] == []
    gw.turn_gates["Mensch"].set()
    await _turns(gw, 1)
