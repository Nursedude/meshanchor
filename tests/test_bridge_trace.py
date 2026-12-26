"""BIC-2 bridged legs on MeshAnchor — one entry per accepted message, one
verdict per receiver. Twin of MeshForge's file (operator-accepted wording,
2026-12-22); the judge itself is tested there and byte-locked here.

END: a message with one receiver up and one off reads delivered for the first
and never for the second; the same text sent twice = two entries.
"""
from __future__ import annotations

import asyncio
import sys
import threading
from queue import Queue
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import gateway.bridge_trace as bt
from gateway import delivery_counters as dc
from gateway.bridge_health import SubsystemState
from gateway.canonical_message import CanonicalMessage
from gateway.message_queue import PersistentMessageQueue
from tests.test_rns_bridge import bridge  # noqa: F401 — fixture
from tests.test_rns_bridge import TestCircuitBreakerWiringIssue74 as _CB
from utils import delivery_messages_view as view

UP, OFF = "aa" * 16, "bb" * 16


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("MESHANCHOR_DELIVERY_COUNTERS_DB",
                       str(tmp_path / "delivery.db"))
    monkeypatch.setattr(bt, "_unsaved", 0)
    dc._reset_singleton_for_tests()
    yield
    dc._reset_singleton_for_tests()


@pytest.fixture
def queue(tmp_path):
    q = PersistentMessageQueue(db_path=str(tmp_path / "q.db"))
    yield q
    q.stop_processing()


def _traces():
    return dc.get_singleton().snapshot()["traces"]


def _entry(n=0):
    return {(l["protocol"], l["recipient"]): (l["state"], l["reason"])
            for l in _traces()["messages"][n]["legs"]}


def _legs(n=0):
    return {k: v[0] for k, v in _entry(n).items()}


@pytest.fixture
def live(bridge, allow_rns_tx):  # noqa: F811
    """The real bridge over fake RNS and a real in-process MeshCore handler."""
    from gateway.meshcore_handler import MeshCoreHandler
    rns, lxmf = _CB._fake_rns_lxmf_modules()
    made = []

    def _lxm(*a, **k):
        made.append(MagicMock())
        return made[-1]
    lxmf.LXMessage.side_effect = _lxm
    _CB()._prime(bridge)
    bridge.config.rns.get_lxmf_destinations = lambda: [UP, OFF]
    bridge.config.load_error = None
    bridge.config.meshcore = SimpleNamespace(
        dm_replies_enabled=True, bridge_target_channel=1)
    bridge.config.meshtastic_reemit = None
    bridge.config.meshtastic_egress = None
    bridge.config.meshtastic.channel = 0
    bridge.health.get_subsystem_state = lambda n: bridge.states.get(
        n, SubsystemState.HEALTHY)
    bridge.states = {}
    bridge.can_send_to = lambda *_a: True
    bridge._stop_event.wait = lambda *_a: True
    bridge._persistent_queue = None
    bridge._mesh_handler = MagicMock()
    bridge._mesh_handler.send_text.return_value = False
    h = MeshCoreHandler.__new__(MeshCoreHandler)
    h._connected, h._send_queue = True, Queue(maxsize=5)
    h.stats, h._stats_lock, h.health = {}, threading.Lock(), MagicMock()
    h.record_chat_message = lambda **k: None
    h._accept_dm_reply = lambda ctx: ctx
    h._store_dm_final = h._store_dm_outcome = lambda *a, **k: None
    h._note_dm_resolved = lambda ctx, contact: ctx
    h._emit_dm_notice = lambda *a, **k: None
    h.watched = []
    h._register_dm_ack_watch = lambda evt, dest, ctx: h.watched.append(ctx)
    ok = SimpleNamespace(type="MSG_SENT", payload={"expected_ack": b"\1\2\3\4"})
    contacts = SimpleNamespace(type="CONTACTS", payload={
        "k": {"adv_name": "Bob", "public_key": "ab" * 32}})
    h._meshcore = SimpleNamespace(commands=SimpleNamespace(
        send_chan_msg=AsyncMock(return_value=ok),
        send_msg=AsyncMock(return_value=ok),
        get_contacts=AsyncMock(return_value=contacts)))
    bridge._meshcore_handler = h
    bridge.mc, bridge.made, bridge.fake_rns = h, made, rns
    with patch.dict(sys.modules, {"RNS": rns, "LXMF": lxmf}), \
            patch("utils.tx_guard.assert_meshcore_tx_allowed"):
        yield bridge


def _mc_message(text="hi"):
    return CanonicalMessage(content=text, source_network="meshcore",
                            source_address="abcdef12", is_broadcast=True)


def _rns_message(text="hi", **meta):
    from gateway.rns_bridge import BridgedMessage
    return BridgedMessage(
        source_network="rns", source_id="cc" * 16, destination_id=None,
        content=text, is_broadcast=True,
        metadata={"source_verified": True, "lxmf_field_keys": [], **meta})


def _from_rns(b, msg):
    """RNS → bridge loop → MeshCore hand-off, as the loop runs it."""
    with bt.message(msg, b._leg_source(msg), "meshtastic"):
        b._dispatch_rns_dequeued(msg)
    while not b._bridge_to_meshcore_queue.empty():
        m = b._bridge_to_meshcore_queue.get_nowait()
        with bt.message(m, b._leg_source(m)):
            b._process_bridge_to_meshcore(m)


def _air(b):
    """The MeshCore worker's turn: another thread, no ambient trace."""
    t = threading.Thread(target=lambda: asyncio.run(b.mc._process_outbound()))
    t.start()
    t.join(5)


def _prove(lxm):
    t = threading.Thread(target=lambda: lxm.register_delivery_callback
                         .call_args[0][0](MagicMock()))
    t.start()
    t.join(5)


# ── END: MeshCore → RNS ──────────────────────────────────────────────

def test_one_peer_up_one_silent(live):
    live._dispatch_meshcore_dequeued(_mc_message())
    _prove(live.made[0])

    assert _legs() == {("rns", UP): "delivered", ("rns", OFF): "sent_no_proof",
                       ("meshtastic", "^all"): "failed"}


def test_one_peer_with_no_path_says_so(live):
    live.fake_rns.Transport.has_path.side_effect = lambda h: h.hex() == UP
    live._dispatch_meshcore_dequeued(_mc_message())

    assert _entry()[("rns", OFF)] == ("failed", "no path")


def test_the_same_text_twice_is_two_entries_and_one_proof_covers_one(live):
    live._dispatch_meshcore_dequeued(_mc_message())
    live._dispatch_meshcore_dequeued(_mc_message())
    _prove(live.made[0])

    assert len(_traces()["messages"]) == 2
    assert _legs(0)[("rns", UP)] == "sent_no_proof"   # newest first
    assert _legs(1)[("rns", UP)] == "delivered"


@pytest.mark.parametrize("state,want", [
    (SubsystemState.DISABLED, "failed"), (SubsystemState.DISCONNECTED, "failed")])
def test_rns_down_names_every_place_once(live, state, want):
    live.states["rns"] = state
    live._dispatch_meshcore_dequeued(_mc_message())
    assert _legs()[("rns", "")] == want
    assert "unknown" not in _legs().values()


def test_a_meshcore_only_setup_reads_not_sent_not_failed(live):
    live.config.rns.get_lxmf_destinations = lambda: []
    live.states["meshtastic"] = SubsystemState.DISABLED
    live._dispatch_meshcore_dequeued(_mc_message())
    assert set(_legs().values()) == {"not_sent"}


def test_a_reply_notice_is_not_a_bridged_message(live):
    live._route_dm_notice = lambda m: None
    m = _mc_message()
    m.metadata["dm_reply_notice"] = {}
    live._dispatch_meshcore_dequeued(m)
    assert _traces()["messages"] == []


def test_a_raise_mid_way_leaves_unknown_never_a_missing_receiver(live):
    live.send_to_rns = MagicMock(side_effect=RuntimeError("boom"))
    live._dispatch_meshcore_dequeued(_mc_message())
    assert _legs()[("rns", UP)] == _legs()[("rns", OFF)] == "unknown"


# ── END: RNS → MeshCore, across the radio worker ─────────────────────

def test_a_channel_send_waits_for_the_radio_then_reads_sent(live):
    _from_rns(live, _rns_message())
    assert _legs()[("meshcore", "^all")] == "queued"
    _air(live)
    assert _legs() == {("meshcore", "^all"): "sent_broadcast",
                       ("meshtastic", "^all"): "failed"}
    assert len(_traces()["messages"]) == 1


def test_a_companion_refusal_reads_failed(live):
    live.mc._meshcore.commands.send_chan_msg.return_value = SimpleNamespace(
        is_error=lambda: True, payload={"reason": "table_full"})
    _from_rns(live, _rns_message())
    _air(live)
    assert _legs()[("meshcore", "^all")] == "failed"


def test_a_transmit_guard_refusal_reads_failed(live):
    from utils.tx_guard import TransmitBlocked
    _from_rns(live, _rns_message())
    with patch("utils.tx_guard.assert_meshcore_tx_allowed",
               side_effect=TransmitBlocked("no")):
        _air(live)
    assert _legs()[("meshcore", "^all")] == "failed"


def test_a_private_request_is_delivered_only_by_its_own_receipt(live):
    for _ in range(2):
        _from_rns(live, _rns_message(f"@Bob hello {_}"))
        _air(live)
    key = ("meshcore", bt.CONTACT)
    assert _legs(0)[key] == _legs(1)[key] == "sent_no_proof"
    assert _legs(0)[("meshtastic", "")] == "not_sent"
    out = SimpleNamespace(kind="delivered", ctx=live.mc.watched[0], code="x",
                          elapsed_s=1.0, window_s=9.0)
    live.mc._report_dm_outcome(out)
    assert (_legs(1)[key], _legs(0)[key]) == ("delivered", "sent_no_proof")


def test_no_receipt_is_not_a_failure(live):
    _from_rns(live, _rns_message("@Bob hello"))
    _air(live)
    live.mc._report_dm_outcome(SimpleNamespace(
        kind="no_ack_seen", ctx=live.mc.watched[0], code="x", elapsed_s=9.0,
        window_s=9.0))
    assert _legs()[("meshcore", bt.CONTACT)] == "sent_no_proof"


def test_the_contacts_name_is_not_in_the_record(live):
    _from_rns(live, _rns_message("@Bob hello"))
    _air(live)
    with dc.get_singleton()._connect() as conn:
        rows = conn.execute("SELECT * FROM trace_marks").fetchall()
        rows += conn.execute("SELECT recipient FROM events").fetchall()
    assert rows and "Bob" not in str(rows) and "hello" not in str(rows)


def test_a_full_radio_queue_reads_failed(live):
    live.mc._send_queue = Queue(maxsize=1)
    live.mc._send_queue.put("x")
    _from_rns(live, _rns_message())
    assert _legs()[("meshcore", "^all")] == "failed"


@pytest.mark.parametrize("prep,state", [
    (lambda b, m: setattr(b.config.meshcore, "bridge_target_channel", -1), "not_sent"),
    (lambda b, m: setattr(b.config.meshcore, "bridge_target_channel", 999), "failed"),
    (lambda b, m: setattr(m, "content", "[MC:x] hi"), "not_sent"),
    (lambda b, m: setattr(m, "via_internet", True), "not_sent"),
    (lambda b, m: setattr(m, "content", "ACK seq=1 orig=canary-mesh"), "not_sent"),
    (lambda b, m: b._bridge_to_meshcore_queue.__init__(maxsize=1)
        or b._bridge_to_meshcore_queue.put(_mc_message("[MC:y] z")), "failed"),
])
def test_every_way_out_of_the_meshcore_leg_says_why(live, prep, state):
    m = _rns_message()
    prep(live, m)
    _from_rns(live, m)
    mine = [e for e in _traces()["messages"] if e["source"] == "rns"][0]
    got = [l for l in mine["legs"] if l["protocol"] == "meshcore"]
    assert [l["state"] for l in got] == [state] and got[0]["reason"]


@pytest.mark.parametrize("queued", [True, False])
def test_meshcore_down(live, queue, queued):
    if queued:
        queue.register_sender("meshcore", lambda p: True)
        live._persistent_queue = queue
    m = _rns_message()
    with bt.message(m, "rns"):
        bt.plan("meshcore", [""])
        live._bridge_to_meshcore_down(m)
    assert _legs() == {("meshcore", "^all"): "queued" if queued else "failed"}


# ── mesh → RNS, and across the persistent queue ──────────────────────

def _mesh_message(text="test"):
    from gateway.rns_bridge import BridgedMessage
    return BridgedMessage(source_network="meshtastic", source_id="!a1b2c3d4",
                          destination_id=None, content=text, is_broadcast=True)


def _from_mesh(b, msg):
    with bt.message(msg, b._leg_source(msg), "rns"):
        b._process_mesh_to_rns(msg)


def test_mesh_to_rns_names_each_receiver(live):
    _from_mesh(live, _mesh_message())
    _prove(live.made[1])
    assert _legs() == {("rns", UP): "sent_no_proof", ("rns", OFF): "delivered"}


@pytest.mark.parametrize("text,dests,state", [
    ("[RNS:abcd] echo", [UP], "not_sent"), ("x", [], "failed")])
def test_mesh_to_rns_ways_out(live, text, dests, state):
    live.config.rns.get_lxmf_destinations = lambda: dests
    _from_mesh(live, _mesh_message(text))
    assert _legs() == {("rns", ""): state}


def test_a_failed_leg_put_on_the_queue_is_the_rows_story(live, queue):
    live._persistent_queue = queue
    queue.register_sender("rns", lambda p: True)
    live.fake_rns.Transport.has_path.side_effect = lambda h: h.hex() == UP
    _from_mesh(live, _mesh_message())
    assert _legs() == {("rns", UP): "sent_no_proof", ("rns", OFF): "queued"}
    queue.process_once()
    assert _legs()[("rns", OFF)] == "sent_no_proof"


def test_a_failed_radio_send_put_on_the_queue_is_one_line(live, queue):
    live._persistent_queue = queue
    queue.register_sender("meshtastic", lambda p: True)
    _from_rns(live, _rns_message())
    assert _legs()[("meshtastic", "^all")] == "queued"


def test_a_retried_egress_row_is_judged_by_its_end(live, queue):
    # review r1 #1: each failed retry left one more FAILED on a sent message
    live._mesh_handler = None
    live.config.meshtastic_egress = SimpleNamespace(
        enabled=True, host="h", port=1, tls=False, channel_index=0)
    live._persistent_queue = queue
    queue.register_sender("meshtastic", live._queue_send_meshtastic_egress)
    with patch("gateway.meshtastic_protobuf_client.send_text_direct",
               side_effect=[False, False, True]):
        _from_rns(live, _rns_message())
        for want in ("queued", "sent_broadcast"):
            with queue._get_connection() as conn:
                conn.execute("UPDATE messages SET retry_after = NULL")
            queue.process_once()
            assert _legs()[("meshtastic", "^all")] == want


def test_a_queue_row_in_the_radios_memory_is_not_sent_yet(live, queue):
    queue.register_sender("meshcore", live.mc.queue_send)
    live._persistent_queue = queue
    m = _rns_message()
    with bt.message(m, "rns"):
        live._bridge_to_meshcore_down(m)
    queue.process_once()
    assert _legs() == {("meshcore", "^all"): "queued"}
    _air(live)
    assert _legs() == {("meshcore", "^all"): "sent_broadcast"}


def test_the_trace_keys_do_not_ride_into_a_notice(live):
    _from_rns(live, _rns_message("@Bob hello"))
    _air(live)
    new = set(live.mc.watched[0]) - {"contact", "origin", "requester"}
    assert new and all(k.startswith("_dm_") for k in new)


def test_a_shed_row_is_charged_to_its_own_message(queue):
    queue._max_queue_size = 1
    queue.register_sender("rns", lambda p: True)
    for text in ("one", "two"):
        with bt.message(SimpleNamespace(source_id=text), "mqtt"):
            queue.enqueue({"message": text, "destination_hash": UP}, "rns",
                          source="mqtt")
    assert (_legs(1), _legs(0)) == ({("rns", UP): "failed"}, {("rns", UP): "queued"})


def test_an_existing_db_gains_the_columns(tmp_path):
    import sqlite3
    p = tmp_path / "old.db"
    with sqlite3.connect(p) as c:
        c.execute("CREATE TABLE events (ts REAL, id TEXT, state TEXT, "
                  "protocol TEXT, drop_reason TEXT, note TEXT, source TEXT)")
    c.close()
    d = dc.DeliveryCounters(db_path=p)
    with d._connect() as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(events)")}
    assert {"recipient", "trace_id"} <= cols


# ── the screen ───────────────────────────────────────────────────────

def _screen(doc, organ="ok"):
    return view.render_messages(fetcher=lambda _u: doc,
                                unit_resolver=lambda _u: (organ, 1),
                                unit_enabled_fn=lambda _u: True)


def test_every_state_has_words():
    assert set(view.WORDS) == set(bt.STATES)


def test_the_screen_shows_the_real_record(live):
    _from_rns(live, _rns_message("@Bob hello"))
    _air(live)
    text = _screen(dc.get_singleton().snapshot())
    assert "from rns cccccccc" in text
    assert "meshcore, one contact: sent, no proof seen" in text
    assert max(map(len, text.splitlines()[1:])) <= 74


@pytest.mark.parametrize("doc,want", [
    ({}, "older than per-message"), ({"traces": None}, "could not be read"),
    ({"traces": {"messages": [], "hidden": 0, "write_errors": 0}},
     "has not said that it traces"),
    ({"traces": {"messages": [{"ts": float("inf"), "legs": []}]}}, "time unknown"),
    ({"traces": {"messages": [], "since": 1, "hidden": 0, "write_errors": 0}},
     "No message has been bridged"),
    ({"traces": {"messages": [], "since": 1, "hidden": 3, "write_errors": 0}},
     "none can be shown whole"),
    ({"traces": {"messages": [{"legs": [{"state": "new"}]}, 7]}}, "newer than"),
])
def test_the_screen_never_calls_blindness_quiet(doc, want):
    text = " ".join(_screen(doc).split())
    assert want in text


def test_a_stopped_daemon_is_said():
    text = _screen({"traces": {"messages": [], "hidden": 0}}, organ="down")
    assert "not seen running" in " ".join(text.split())


def test_the_bridge_says_it_traces_before_any_thread_starts(live):
    import inspect
    src = inspect.getsource(type(live).start)
    assert 0 < src.index("say_tracing()") < src.index("threading.Thread(")
    bt.say_tracing()
    assert "No message has been bridged" in _screen(dc.get_singleton().snapshot())
