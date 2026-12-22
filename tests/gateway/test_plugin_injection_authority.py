"""WB-1801: Werkbank-board input (``PluginContext.inject_message``) under the session authority.

A plugin turn enters the durable FIFO as a trusted producer admission (``admit_automation``). The fork's
plugin descriptor rides that admission: the sender-chosen ``client_message_id`` (WB-1127), the reply anchor
(WB-1128/1148) and attachments (WB-1174/1574/1639), captured into the durable inputs store first. A board
slash command (WB-1256) never enters the FIFO, exactly like a native command: it takes the in-process
command path. The admission's validation stays closed: unknown metadata keys are still refused.
"""
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.platforms.event import MessageEvent, MessageType
from hermes_state_runtime import RuntimeStoreError, list_session_admissions
from tests.gateway.test_automation_notification_category import _native_owner

_PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4"
        b"\x89\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82")


def _automation_rows(authority, metadata):
    owner = authority.logical_owner(metadata["gateway_session_id"])
    return [r for r in list_session_admissions(authority.db, session_id=owner, pending_only=False)
            if (r["payload"].get("native_text_v1") or {}).get("automation")]


@pytest.mark.asyncio
async def test_plugin_text_carries_client_id_and_reply_anchor_through_the_fifo(tmp_path, monkeypatch):
    from gateway.run_plugin_injection import client_message_metadata, injecting_plugin
    from gateway.session_envelope import restore_native
    runner, authority, adapter, source, metadata = await _native_owner(tmp_path, monkeypatch, "human-1")
    try:
        admitted = await runner._admit_plugin_injection(
            adapter, source, session_key=metadata["gateway_session_key"],
            session_id=metadata["gateway_session_id"], content="Hallo vom Board", plugin_id="werkbank",
            client_message_id="wb-7", reply_to_message_id="123")
        assert admitted is True
        [row] = _automation_rows(authority, metadata)
        assert row["payload"]["native_text_v1"]["automation"]["plugin"] == {
            "id": "werkbank", "client_message_id": "wb-7", "reply_to": "123"}
        event = restore_native(row["payload"], runner)
        assert event.internal is True and event.text == "Hallo vom Board"
        assert event.reply_anchor_override == "123"
        assert injecting_plugin(event) == "werkbank"
        assert client_message_metadata(event) == {"client_message_id": "wb-7", "hermes_plugin_id": "werkbank"}
        assert event.message_type == MessageType.TEXT and not event.media_urls
    finally:
        authority.db.close()


@pytest.mark.asyncio
async def test_plugin_attachments_are_captured_durably_before_admission(tmp_path, monkeypatch):
    from gateway.session_envelope import restore_native
    runner, authority, adapter, source, metadata = await _native_owner(tmp_path, monkeypatch, "human-1")
    upload = tmp_path / "cache" / "werkbank" / "bild.png"
    upload.parent.mkdir(parents=True)
    upload.write_bytes(_PNG)
    doc = tmp_path / "cache" / "werkbank" / "notiz.zip"
    doc.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    try:
        assert await runner._admit_plugin_injection(
            adapter, source, session_key=metadata["gateway_session_key"],
            session_id=metadata["gateway_session_id"], content="was ist das?", plugin_id="werkbank",
            client_message_id="wb-8", media_urls=[str(upload)], media_types=["image/png"]) is True
        assert await runner._admit_plugin_injection(
            adapter, source, session_key=metadata["gateway_session_key"],
            session_id=metadata["gateway_session_id"], content="und das?", plugin_id="werkbank",
            media_urls=[str(upload), str(doc)], media_types=["image/png", "application/zip"]) is True
        upload.unlink()  # the board's upload may go away: the admission holds its own durable copy
        doc.unlink()
        photo, mixed = (restore_native(row["payload"], runner) for row in _automation_rows(authority, metadata))
        assert photo.message_type == MessageType.PHOTO and photo.media_types == ["image/png"]
        assert len(photo.media_urls) == 1 and Path(photo.media_urls[0]).read_bytes() == _PNG
        assert Path(photo.media_urls[0]) != upload and photo.media_text_inlined == [False]
        assert photo.metadata["client_message_id"] == "wb-8"
        assert mixed.message_type == MessageType.DOCUMENT
        assert mixed.media_types == ["image/png", "application/zip"] and len(mixed.media_urls) == 2
        assert "client_message_id" not in mixed.metadata
    finally:
        authority.db.close()


@pytest.mark.asyncio
async def test_admission_validation_stays_closed_for_plugin_events(tmp_path, monkeypatch):
    """The plugin descriptor is an exact, validated contract — not a waiver of the metadata check."""
    _runner, authority, adapter, source, metadata = await _native_owner(tmp_path, monkeypatch, "human-1")
    try:
        cases = [
            {**metadata, "hermes_plugin_id": "werkbank", "hermes_plugin_injection": True, "other": 1},
            {**metadata, "hermes_plugin_id": "werkbank"},                      # no injector flag
            {**metadata, "hermes_plugin_injection": True, "client_message_id": "x"},  # no plugin id
            {**metadata, "hermes_plugin_id": "werkbank", "hermes_plugin_injection": True,
             "client_message_id": "x" * 201},
        ]
        for i, meta in enumerate(cases):
            event = MessageEvent(text="t", source=source, internal=True, metadata=meta)
            with pytest.raises(RuntimeStoreError, match="invalid_params"):
                await authority.admit_automation(adapter, event, f"plugin-{i}")
        event = MessageEvent(text="t", source=source, internal=True, metadata={
            **metadata, "hermes_plugin_id": "werkbank", "hermes_plugin_injection": True})
        event.media_urls = ["/etc/hostname"]  # raw paths never pass: only pre-captured references do
        with pytest.raises(RuntimeStoreError, match="invalid_params"):
            await authority.admit_automation(adapter, event, "plugin-raw-media")
        assert _automation_rows(authority, metadata) == []
    finally:
        authority.db.close()


@pytest.mark.asyncio
async def test_board_command_takes_the_in_process_command_path_under_the_authority(monkeypatch):
    import gateway.session_authorities as authorities
    from tests.gateway.test_plugin_message_injection import _entry, _runner
    adapter = SimpleNamespace(handle_message=AsyncMock())
    entry = _entry()
    runner = _runner(entry, adapter)
    authority = SimpleNamespace(admit_automation=AsyncMock(), route_epoch=lambda _route: 0)
    monkeypatch.setattr(authorities, "active_authority", lambda _runner: authority)

    assert await runner._dispatch_plugin_message_injection(
        session_key=entry.session_key, content="/model", plugin_id="werkbank",
        client_message_id="wb-cmd", as_command=True) is True
    authority.admit_automation.assert_not_awaited()
    event = adapter.handle_message.await_args.args[0]
    assert event.text == "/model" and event.allow_gateway_control is True and event.internal is True
    assert event.metadata["hermes_plugin_command"] is True and event.metadata["client_message_id"] == "wb-cmd"

    adapter.handle_message.reset_mock()
    assert await runner._dispatch_plugin_message_injection(
        session_key=entry.session_key, content="kein Befehl", plugin_id="werkbank",
        client_message_id="wb-txt", reply_to_message_id="55") is True
    adapter.handle_message.assert_not_awaited()
    _adapter, admitted, _identity = authority.admit_automation.await_args.args
    assert admitted.metadata["client_message_id"] == "wb-txt" and admitted.reply_anchor_override == "55"
    assert "hermes_plugin_command" not in admitted.metadata and admitted.allow_gateway_control is False
    await asyncio.sleep(0)
