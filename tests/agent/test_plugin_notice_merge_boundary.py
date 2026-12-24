"""WB-1845: a plugin's own line (a board handover: another agent's text, framed as data) never becomes part of
the owner's message. A notice replayed after a restart has no answer behind it, so the owner's next message
makes a durable ``user;user`` pair; the alternation repair joined the two and dropped ``display_kind``. The
rows stay apart in history; providers that require alternation get them joined on the request copy only.
"""
from types import SimpleNamespace

import pytest

from agent.agent_runtime_helpers import drop_thinking_only_and_merge_users, repair_message_sequence
from tests.agent import test_in_place_preflight_rewind as _rewind
from tests.agent.test_in_place_preflight_rewind import _turn

session = _rewind.session  # shared fixture
PLUGIN = "platforms/werkbank"
FRAMED = "[Werkbank · Übergabe] @file:notiz.txt"
KIND = "internal_notification"


def _notice(text=FRAMED, **metadata):
    return {"role": "user", "content": text, "display_kind": KIND,
            "display_metadata": {"hermes_plugin_id": PLUGIN, **metadata}}


def _owner(text="Und jetzt?", **fields):
    return {"role": "user", "content": text, **fields}


@pytest.mark.parametrize("rows", [
    [_notice(), _owner()],
    [_owner(), _notice()],
    [_notice(), _notice("vom Brett", client_message_id="wb-1")],  # the owner's words, typed on the board
], ids=["notice first", "owner first", "owner on the board"])
def test_a_notice_and_the_owners_row_stay_apart_in_history_and_join_on_the_wire(rows):
    history = [dict(row) for row in rows]
    assert repair_message_sequence(None, history) == 0 and history == rows
    [sent] = drop_thinking_only_and_merge_users(history)
    assert sent["content"] == "\n\n".join(row["content"] for row in rows)
    assert history == rows  # only the request copy was joined


@pytest.mark.parametrize("rows, kind", [
    ([_owner("eins"), _owner("zwei")], None),
    ([_notice("eins"), _notice("zwei")], KIND),
    ([_notice("eins", client_message_id="wb-1"), _owner("zwei")], None),
    ([_owner("eins", display_kind="model_switch"), _owner("zwei")], None),
], ids=["owner", "notices", "board message", "marker"])
def test_every_other_pair_merges_as_before(rows, kind):
    history = [dict(row) for row in rows]
    assert repair_message_sequence(None, history) == 1
    assert (history[0]["content"], history[0].get("display_kind")) == ("eins\n\nzwei", kind)


@pytest.mark.parametrize("surface", ["resume", "gateway"])
def test_after_a_compaction_the_notice_is_still_the_plugins_and_retry_takes_the_owners_words(session, surface):
    from agent.context_compressor import history_before_user_originated_turn, user_originated_turn_view
    db, agent = session
    cli = SimpleNamespace(conversation_history=[])
    for n in range(1, 14):
        _turn(db, agent, cli, surface, n, 5_000)
    db.append_message("sid", "user", FRAMED, display_kind=KIND, display_metadata={"hermes_plugin_id": PLUGIN})
    if surface == "resume":
        cli.conversation_history = db.get_resume_conversations("sid")[0]
    _turn(db, agent, cli, surface, 14, 200_000)  # the owner's message right behind it; the next turn compacts first
    wire = agent.client.chat.completions.create.call_args.kwargs["messages"]
    assert [m["role"] for m in wire[-2:]] == ["assistant", "user"]
    assert wire[-1]["content"].startswith(FRAMED + "\n\nU14 ")

    _turn(db, agent, cli, surface, 15, 20_000)

    assert getattr(agent, "_last_compaction_in_place", None) is True
    rows = db.get_messages_as_conversation("sid", repair_alternation=True)
    [notice] = [row for row in rows if FRAMED in str(row["content"])]
    assert (notice["content"], notice["display_kind"]) == (FRAMED, KIND)
    assert notice["display_metadata"]["hermes_plugin_id"] == PLUGIN
    # /retry of the turn right behind the notice
    index = next(i for i, row in enumerate(rows) if str(row["content"]).startswith("U14 "))
    view = user_originated_turn_view(rows[index])
    assert view["content"] == "U14 please continue with the next step"
    before, _live = history_before_user_originated_turn(rows, index)
    assert before[-1]["content"] == FRAMED and user_originated_turn_view(before[-1]) is None
