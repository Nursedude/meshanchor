"""An RNS sender whose message stops at the gateway is told, cheaply and only
when he has proven who he is (operator 2026-12-23; MeshForge twin of the same
name). After a restart his key is unknown, so his first refused message was
refused in silence (live 10:38): it is checked again once the key is here.
"""
from types import SimpleNamespace

import pytest

from gateway import dm_notice_router as dnr, notice_limit
from tests.test_bic2_ma_1d_requester_notices import _FakeLXMF, _FakeRNS, _notes
from tests.test_rns_bridge import bridge  # noqa: F401 — fixture
from tests.test_rns_node_address_refused import (  # noqa: F401 — fixture b
    HUMAN, MOC_GW, _lxm, _receive, b)

ME = HUMAN.hex()


@pytest.fixture
def g(b, monkeypatch):  # noqa: F811
    """The bridge with its REAL notice router, on fake RNS/LXMF."""
    del b._route_dm_notice, b._rns_ingress_admits
    b.rns, b.lxmf = _FakeRNS(), _FakeLXMF()
    b.spawned = []
    monkeypatch.setattr("gateway.bridge_rns_events_mixin._spawn",
                        lambda fn, *a: b.spawned.append(fn) or fn(*a))
    # rnsd's own table, which has_path does NOT read (live 12-23 13:27)
    b.rns.rnsd, b.rns.looks = True, []
    b.rns.Reticulum = SimpleNamespace(get_instance=lambda: SimpleNamespace(
        get_next_hop=lambda d: b.rns.looks.append(d) or (
            b"via" if b.rns.rnsd else None)))
    b.clock = {"t": 1000.0}
    b.key = None
    monkeypatch.setattr(dnr, "_rns_modules", lambda: (b.rns, b.lxmf))
    monkeypatch.setattr(dnr, "assert_rns_tx_allowed", lambda **k: None)
    monkeypatch.setattr(dnr, "_mono", lambda: b.clock["t"])
    monkeypatch.setattr(notice_limit, "_mono", lambda: b.clock["t"])
    monkeypatch.setattr(dnr, "reverified", lambda packed: b.key)
    monkeypatch.setattr("commands.messaging.store_incoming", lambda **k: None)
    b._connected_rns, b._lxmf_source, b._lxmf_router = True, object(), SimpleNamespace(
        handle_outbound=lambda m: None)
    b._rns_ingress_admits = lambda *a, **k: True
    b.texts = lambda: [m.content for m in b.lxmf.sent]
    return b


def _late(content="@!deadbeef secret", source=HUMAN, reason=0x01, fields=None):
    m = _lxm(content, source=source, verified=False, fields=fields)
    m.unverified_reason, m.packed = reason, b"signed"
    return m


def test_he_is_told_once_his_key_arrives(g):
    g.rns.identity = False
    _receive(g, _late())
    assert g.texts() == [] and g.wire == []
    g._drain_dm_notices()
    assert len(g.rns.requests) == 1                # asked once, not hammered
    g.rns.identity, g.key = True, True
    g._drain_dm_notices()
    g._drain_dm_notices()
    (text,) = g.texts()
    assert "Not sent" in text and "deadbeef" in text and "secret" not in text


def test_just_after_a_restart_only_rnsd_knows_the_way(g):
    """Drill 3, live: this process's own path table is empty."""
    g.rns.path = g.rns.identity = False
    ask = g.rns.Transport.request_path

    def answered(h):
        ask(h)
        g.rns.path = g.rns.identity = g.key = True
    g.rns.Transport.request_path = answered
    _receive(g, _late())
    g._drain_dm_notices()
    g._drain_dm_notices()
    assert len(g.rns.requests) == 1
    (text,) = g.texts()
    assert "Not sent" in text and "deadbeef" in text


def test_a_hung_rnsd_does_not_hold_the_bridge_loop(g, monkeypatch):
    """The question to rnsd has no bound of its own (measured: 11.7 s)."""
    g.rns.path = False
    monkeypatch.setattr("gateway.bridge_rns_events_mixin._spawn",
                        lambda fn, *a: g.spawned.append(fn))   # never returns
    _receive(g, _late())
    for _ in range(3):
        g._drain_dm_notices()
    assert g.rns.looks == [] and len(g.spawned) == 1


def test_a_forged_sender_is_never_told(g):
    g.key = False
    _receive(g, _late())
    g.key = True
    g._drain_dm_notices()
    assert g.texts() == []
    assert _notes(g)[-1] == (7, "undeliverable", dnr.NOT_HIS)


def test_the_wait_ends(g):
    _receive(g, _late())
    g.clock["t"] += dnr.NOTICE_PATH_WAIT_S + 1
    g._drain_dm_notices()
    g.key = True
    g._drain_dm_notices()
    assert g.texts() == []
    assert _notes(g)[-1] == (7, "undeliverable", dnr.UNKNOWN_IDENTITY)


def test_a_claimed_sender_is_never_searched_for(g):
    g.rns.path = g.rns.rnsd = False
    _receive(g, _late())
    g._drain_dm_notices()
    g._drain_dm_notices()
    assert g.rns.requests == [] and len(g.rns.looks) == 1


def test_a_wrong_signature_is_not_looked_at_twice(g):
    g.key = True
    _receive(g, _late(reason=0x02))
    assert g.texts() == []


def test_a_gateway_s_copy_is_not_answered(g):
    g.key = True
    _receive(g, _late(fields={"meshforge_relayed_by": "ee" * 16}))
    assert g.texts() == []


def test_claims_are_capped(g):
    g.key = True
    for i in range(20):
        _receive(g, _late(source=bytes.fromhex(f"{i:032x}")))
    assert len(g.texts()) == 6


def test_an_at_name_message_refused_after_a_restart_is_told_too(g):
    """The reply leg refuses a claimed sender before any TX (1d Q7)."""
    _receive(g, _late("@BORG secret"))
    assert g.wire == [] and g.texts() == []
    g.key = True
    g._drain_dm_notices()
    (text,) = g.texts()
    assert "Not sent" in text and "BORG" in text and "again" in text
    assert "secret" not in text


def test_three_refusal_notices_an_hour_and_the_third_says_so(g):
    """A bot that answers a notice with another @!node must not start a loop."""
    from gateway.dm_delivery import reason_word
    rows = iter(range(1, 99))
    g._meshcore_handler.record_dm_refusal.side_effect = lambda *a: next(rows)

    def types(*nodes, source=HUMAN):
        for n in nodes:
            _receive(g, _lxm(f"@!{n} hi", source=source))
    g._lxmf_router = None                          # nothing can leave:
    types("aaaa0001")                              # ...costs him nothing
    g.clock["t"] += dnr.NOTICE_PATH_WAIT_S + 1
    g._drain_dm_notices()
    g._lxmf_router = SimpleNamespace(handle_outbound=lambda m: None)
    types("aaaa0001", "aaaa0001", "aaaa0002", "aaaa0003", "aaaa0004")
    said = g.texts()
    assert [t.count("last such") for t in said] == [0, 0, 1]
    held = [n for n in _notes(g) if n[1] == "held"]
    assert held == [(3, "held", dnr.ENOUGH_TOLD), (6, "held", dnr.ENOUGH_TOLD)]
    assert reason_word(dnr.ENOUGH_TOLD) == dnr.ENOUGH_TOLD
    assert g.stats["meshcore_dm_notice_limited"] == 2
    types("aaaa0001", source=bytes.fromhex("77" * 16))     # someone else
    assert len(g.texts()) == 4
    # a wrong name the MeshCore DM leg found out is one more refusal; what
    # became of a DM that was tried is always told
    him = {"leg": "rns", "lxmf": ME, "relayed": False}
    for refusal in (True, False):
        g._route_dm_notice(SimpleNamespace(content="x", metadata={
            "dm_reply_notice": {"requester": him}, "dm_notice_row": 50 + refusal,
            "dm_refusal": refusal}))
    assert len(g.texts()) == 5 and _notes(g)[-2] == (51, "held", dnr.ENOUGH_TOLD)
    g._record_ingress_refusal = lambda *a, **k: None
    g._rns_ingress_admits = lambda *a, **k: False
    _refused(g, _lxm("hello all"))                 # not on the list: own limit
    g._rns_ingress_admits = lambda *a, **k: True
    assert len(g.texts()) == 6
    g.clock["t"] += 3600
    types("aaaa0001")
    assert len(g.texts()) == 7 and g.wire == []


# ── not on the list ──

@pytest.fixture
def closed(g):
    g._rns_ingress_admits = lambda *a, **k: False
    g._record_ingress_refusal = lambda *a, **k: None
    return g


def _refused(g, m):
    g._on_lxmf_receive(m)
    assert g._rns_to_mesh_queue.empty()
    g._drain_dm_notices()


def test_an_unlisted_sender_is_told_once_a_day(closed):
    for _ in range(3):
        _refused(closed, _lxm("hello all"))
    (text,) = closed.texts()
    assert "Not sent" in text and "list" in text and "hello" not in text
    closed.clock["t"] += 86399
    _refused(closed, _lxm("hello all"))
    assert len(closed.texts()) == 1                # a DAY, not an hour
    closed.clock["t"] += 1
    _refused(closed, _lxm("hello all"))
    assert len(closed.texts()) == 2


@pytest.mark.parametrize("listed,says", [(True, "send the message again"),
                                         (False, "on its list")])
def test_after_a_restart_a_list_still_tells_him(closed, listed, says):
    """Enforce refuses a source LXMF cannot check before any @name is read."""
    closed.rns_ingress_posture = lambda: {"identities": [ME] if listed else []}
    _refused(closed, _late("hello all"))
    assert closed.texts() == [] and not closed.key
    closed.key = True
    closed._drain_dm_notices()
    closed._drain_dm_notices()
    (text,) = closed.texts()
    assert "Not sent" in text and says in text and "hello" not in text
    assert closed.wire == []


def test_the_day_counts_for_a_late_key_too(closed):
    closed.rns_ingress_posture = lambda: {"identities": []}
    closed.key = True
    _refused(closed, _lxm("one"))
    _refused(closed, _late("two"))
    assert len(closed.texts()) == 1
    assert not closed.__dict__.get("_dm_notice_pending")


def test_the_inbox_is_bounded(closed):
    for _ in range(50):
        closed._notice_from_rx(SimpleNamespace(metadata={}, content=""))
    assert len(closed._dm_notice_inbox) == 8


def test_the_lxmf_thread_only_leaves_the_notice(closed):
    closed._on_lxmf_receive(_lxm("hello all"))
    assert closed.texts() == [] and not closed.__dict__.get("_dm_notice_pending")
    closed._drain_dm_notices()
    assert len(closed.texts()) == 1


def test_strangers_cannot_make_the_gateway_transmit(closed):
    for i in range(40):
        _refused(closed, _lxm("x", source=bytes.fromhex(f"{i:032x}")))
    assert len(closed.texts()) == 6


def test_no_route_means_no_search(closed):
    closed.rns.path = closed.rns.rnsd = False
    _refused(closed, _lxm("hello all"))
    assert closed.texts() == [] and closed.rns.requests == []


@pytest.mark.parametrize("m", [
    _lxm("x", verified=False),
    _lxm("x", fields={"meshforge_relayed_by": "ee" * 16}),
    _lxm("x", fields={"meshforge_source_network": "meshtastic"}),
    _lxm("[Mesh:bob] x"),
])
def test_claims_and_gateway_copies_are_not_answered(closed, m):
    _refused(closed, m)
    assert closed.texts() == []


def test_a_failed_notice_changes_nothing(closed):
    closed._tell_unlisted = lambda m: 1 / 0
    before = closed.stats.get("errors", 0)
    closed._on_lxmf_receive(_lxm("x"))
    assert closed.stats.get("errors", 0) == before


def test_the_log_neither_claims_a_bridge_nor_quotes(monkeypatch):
    from gateway import bridge_cli
    lines = []
    monkeypatch.setattr(bridge_cli, "logger", SimpleNamespace(info=lines.append))
    bridge_cli.on_message(SimpleNamespace(
        source_network="rns", destination_id=None, content="@ZZZZ the gate code"))
    (line,) = lines
    assert "gate" not in line and "ZZZZ" not in line
    assert "Message bridged" not in line and "rns" in line
