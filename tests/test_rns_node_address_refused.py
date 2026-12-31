"""An RNS message addressed to ONE Meshtastic node (``@!hex text``) is private.

MeshAnchor has no addressed Meshtastic send, so until 2026-12-23 such a
message was bridged as chatter: the whole Meshtastic channel AND the MeshCore
channel read it, radio up or down. It is now refused, and the sender is told.

Driven through the real bridge from ``_on_lxmf_receive`` to the two sends.
"""
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from gateway.node_address_refusal import (REASON, private_node_address)
from tests.test_rns_bridge import bridge  # noqa: F401 — the mocked-bridge fixture

HUMAN = bytes.fromhex("872ea45d" + "0" * 24)
MOC_GW = bytes.fromhex("3dfbdb5d" + "1" * 24)
NODE = "@!b29fa244"


def _lxm(content, *, source=HUMAN, title="", fields=None, verified=True):
    return SimpleNamespace(source_hash=source, content=content, title=title,
                           fields=fields or {}, stamp=None,
                           signature_validated=verified,
                           unverified_reason=None if verified else 0x02)


@pytest.fixture
def b(bridge):  # noqa: F811
    """The bridge with both radio legs spied; every wire text in ``wire``."""
    bridge.wire = []
    bridge._mesh_handler.is_connected = True
    bridge.meshtastic_path_available = lambda: True
    bridge.send_to_meshtastic = lambda text, *a, **k: (
        bridge.wire.append(("mesh", text)) or True)
    bridge.send_to_meshcore = lambda text, *a, **k: (
        bridge.wire.append(("meshcore", text)) or True)
    bridge._requeue_failed_message = lambda msg, dest, **k: (
        bridge.wire.append(("queued:" + dest, msg.content)) or True)
    bridge._meshcore_handler = MagicMock()
    bridge._meshcore_handler.record_dm_refusal.return_value = 7
    bridge.config.meshcore.dm_replies_enabled = True
    bridge.config.meshcore.bridge_target_channel = 1
    bridge.config.meshtastic.channel = 2
    bridge.config.bridge_mode = "meshcore_bridge"
    bridge._router.should_bridge = lambda msg: True
    bridge._rns_ingress_admits = lambda *a, **k: True
    bridge._dual_path_dedup_on = lambda: False
    bridge._resolve_bridge_target_channel = lambda msg: 1
    bridge.notices = []
    bridge._route_dm_notice = bridge.notices.append
    return bridge


def _receive(b, lxm):
    """What the LXMF thread and then the bridge loop do with one message."""
    b._on_lxmf_receive(lxm)
    b._dispatch_rns_dequeued(b._rns_to_mesh_queue.get_nowait())
    while not b._bridge_to_meshcore_queue.empty():
        b._process_bridge_to_meshcore(b._bridge_to_meshcore_queue.get_nowait())


def test_control_ordinary_text_reaches_both_channels(b):
    _receive(b, _lxm("hello all"))
    assert sorted(leg for leg, _ in b.wire) == ["mesh", "meshcore"]
    assert not b.notices


@pytest.mark.parametrize("content", [
    f"{NODE} secret", f"{NODE.upper()} secret", f"  {NODE} secret",
    f"{NODE}\nsecret", f"{NODE}: secret", "@!b29fa24 secret", NODE,
    f"{NODE} secret".encode(),
])
@pytest.mark.parametrize("verified", [True, False])
def test_an_addressed_message_reaches_no_channel(b, content, verified):
    _receive(b, _lxm(content, verified=verified))
    assert b.wire == []
    assert b.stats["rns_to_mesh_node_address_refused"] == 1


def test_radio_down_does_not_queue_it_for_a_later_broadcast(b):
    b.meshtastic_path_available = lambda: False
    _receive(b, _lxm(f"{NODE} secret"))
    assert b.wire == []


def test_the_reply_kill_switch_does_not_publish_it(b):
    b.config.meshcore.dm_replies_enabled = False
    _receive(b, _lxm(f"{NODE} secret"))
    assert b.wire == []


@pytest.mark.parametrize("verified", [True, False])
@pytest.mark.parametrize("text", [f"{NODE} secret", "@BORG secret"])
def test_a_relayed_private_copy_is_refused_and_says_nothing(
        b, monkeypatch, text, verified):
    """MeshForge relays a private message to its peers (_peer_relay.py) once it
    has found the receiver, and answers the author itself. Live 2026-12-30:
    this gateway kept a "not sent" for a message MeshForge had delivered."""
    marks = []
    monkeypatch.setattr("gateway.rns_bridge.bridge_trace.mark",
                        lambda kind, *a, **k: marks.append((kind, k["reason"])))
    b.config.meshcore.dm_replies_enabled = False
    # the control: the same words from their author get one row, one notice
    _receive(b, _lxm(text))
    assert b.wire == [] and len(b.notices) == 1
    assert b._meshcore_handler.record_dm_refusal.call_count == 1
    assert [k for k, _ in marks] == ["failed"]

    refused = dict(b.stats)
    _receive(b, _lxm(text, source=MOC_GW, verified=verified,
                     title="MeshForge Gateway (relay)",
                     fields={"meshforge_relayed_by": MOC_GW.hex(),
                             "meshforge_origin_source_id": HUMAN.hex(),
                             "meshforge_origin_title": "",
                             "meshforge_content_id": "x"}))
    assert b.wire == [] and len(b.notices) == 1
    assert b._meshcore_handler.record_dm_refusal.call_count == 1
    assert marks[1][0] == "not_sent" and "relayed" in marks[1][1]
    # what the other gateway did is not measured here, so it is not claimed
    assert "answers" not in marks[1][1] and len(marks[1][1]) <= 80
    assert b.stats["rns_to_mesh_relayed_copy_refused"] == 1
    for stat in ("node_address", "name"):
        key = f"rns_to_mesh_{stat}_refused"
        assert b.stats.get(key, 0) == refused.get(key, 0)


def test_a_private_reply_that_inherits_a_relay_title_is_refused(b):
    _receive(b, _lxm(f"{NODE} secret", title="Borg via Meshtastic"))
    assert b.wire == []


def test_a_reply_already_public_on_meshtastic_still_bridges(b):
    _receive(b, _lxm(f"{NODE} ACK!", source=MOC_GW,
                     title="Borg via Meshtastic",
                     fields={"meshforge_source_network": "meshtastic"}))
    assert sorted(leg for leg, _ in b.wire) == ["mesh", "meshcore"]
    assert not b.notices


def test_an_at_sign_later_in_the_text_is_chatter(b):
    _receive(b, _lxm(f"ask {NODE} about it"))
    assert sorted(leg for leg, _ in b.wire) == ["mesh", "meshcore"]


class TestTheSenderIsTold:
    def test_a_direct_sender_gets_a_notice_that_says_why(self, b):
        _receive(b, _lxm(f"{NODE} secret"))
        (n,) = b.notices
        assert n.metadata["dm_reply_notice"]["requester"] == {
            "leg": "rns", "lxmf": HUMAN.hex(), "relayed": False, "via": None}
        assert n.metadata["dm_notice_row"] == 7
        assert "not sent" in n.content.lower()
        assert "!b29fa244" in n.content
        assert "secret" not in n.content
        assert "ack" not in n.content.lower()     # auto-responder bounce

    def test_the_row_names_the_node_and_the_reason(self, b):
        _receive(b, _lxm(f"{NODE} secret"))
        (ctx, outcome, reason), _ = (
            b._meshcore_handler.record_dm_refusal.call_args)
        assert ctx == {"contact": "!b29fa244", "origin": "872ea45d"}
        assert (outcome, reason) == ("not_sent", REASON)

    def test_an_unverified_claim_is_never_answered(self, b):
        """The claimed hash belongs to someone else: no notice to them."""
        _receive(b, _lxm(f"{NODE} secret", verified=False))
        assert not b.notices
        (ctx, _, _), _ = b._meshcore_handler.record_dm_refusal.call_args
        assert ctx["origin"] == "?872ea45d"

    @pytest.mark.parametrize("handler", [None, SimpleNamespace()])
    def test_no_reply_store_still_refuses_and_tells(self, b, handler):
        b._meshcore_handler = handler
        _receive(b, _lxm(f"{NODE} secret"))
        assert b.wire == [] and len(b.notices) == 1

    def test_a_failing_store_still_refuses_and_tells(self, b):
        b._meshcore_handler.record_dm_refusal.side_effect = RuntimeError("x")
        _receive(b, _lxm(f"{NODE} secret"))
        assert b.wire == [] and len(b.notices) == 1

    def test_a_failure_while_telling_never_undoes_the_refusal(self, b):
        b._dm_requester = MagicMock(side_effect=RuntimeError("x"))
        _receive(b, _lxm(f"{NODE} secret"))     # must not raise
        assert b.wire == [] and not b.notices

    def test_the_log_never_carries_the_text(self, b, caplog):
        caplog.set_level("DEBUG")
        _receive(b, _lxm(f"{NODE} secret"))
        assert "secret" not in caplog.text


def test_the_reason_is_recordable():
    from gateway.dm_delivery import reason_word
    assert reason_word(REASON) == REASON


def test_the_real_store_row_carries_the_notice_state(tmp_path):
    """record_dm_refusal hands back the row id the notice leg writes to."""
    import threading

    from gateway.dm_delivery import DmDeliveryStore
    from gateway.meshcore_dm_ack_mixin import MeshCoreDmAckMixin

    class H(MeshCoreDmAckMixin):
        def __init__(self):
            self.stats, self._stats_lock = {}, threading.Lock()
            self._dm_store = DmDeliveryStore(db_path=tmp_path / "d.db")
    h = H()
    row = h.record_dm_refusal({"contact": "!b29fa244", "origin": "872ea45d"},
                              "not_sent", REASON)
    h.note_dm_notice(row, "sent")
    (r,) = h._dm_store.recent()
    assert (r["contact"], r["reason"], r["notice"]) == (
        "!b29fa244", REASON, "sent"), json.dumps(r, default=str)
    # closing a row that already exists names that row too
    from gateway.meshcore_dm_ack_mixin import DM_ROW_KEY
    assert h.record_dm_refusal({DM_ROW_KEY: row}, "not_sent", REASON) == row


@pytest.mark.parametrize("content,expected", [
    (f"{NODE} x", "!b29fa244"), ("@!B29FA244 x", "!b29fa244"), ("[unverified] @!b29fa244 x", "!b29fa244"),
    ("@!" + "a" * 99, "!" + "a" * 31), ("@p4 x", None), ("@! wow", None),
    ("", None), (None, None), (7, None),
    ("[meshtastic ch2:!abc] @!b29fa244 x", None),   # bridged: tagged public
])
def test_private_node_address_table(content, expected):
    assert private_node_address(content, source_network=None) == expected


@pytest.mark.parametrize("network", ["meshcore", "rns", "", "Meshtastic?"])
def test_only_the_meshtastic_marker_reads_as_public(network):
    assert private_node_address(f"{NODE} x", source_network=network) == "!b29fa244"


# ── "@name text": private, so refused ONLY where it would reach a channel
# (operator 2026-12-23) ──

def _no_reply_leg(b, how):
    if how == "off":
        b.config.meshcore.dm_replies_enabled = False
    elif how == "no radio":
        b._meshcore_handler = None
    else:                               # a handler that cannot carry a reply
        b._meshcore_handler = SimpleNamespace()


@pytest.mark.parametrize("how", ["off", "no radio", "cannot"])
def test_a_name_message_with_no_reply_leg_reaches_no_channel(b, how):
    _no_reply_leg(b, how)
    _receive(b, _lxm("@BORG secret"))
    assert b.wire == []
    assert b.stats["rns_to_mesh_name_refused"] == 1
    (n,) = b.notices
    text = n.content.lower()
    assert "not sent" in text and "before the @" in text   # how to go public
    assert "secret" not in text and "ack" not in text


@pytest.mark.parametrize("text", ["  @BORG secret", "@BORG\nsecret",
                                  "@" + "B" * 40 + " secret"])
def test_every_shape_of_a_name_message_stays_off_the_channels(b, text):
    b.config.meshcore.dm_replies_enabled = False
    _receive(b, _lxm(text))
    assert b.wire == [] and len(b.notices) == 1


def test_an_unverified_name_message_is_refused_and_nobody_is_told(b):
    b.config.meshcore.dm_replies_enabled = False
    _receive(b, _lxm("@BORG secret", verified=False))
    assert b.wire == [] and not b.notices
    (ctx, outcome, reason), _ = b._meshcore_handler.record_dm_refusal.call_args
    from gateway.node_address_refusal import NAME_REASON
    assert (ctx, outcome, reason) == (
        {"contact": "BORG", "origin": "?872ea45d"}, "not_sent", NAME_REASON)


@pytest.mark.parametrize("text", ["@BORG secret", "  @BORG secret"])
def test_a_name_message_still_goes_to_the_reply_leg_when_it_is_on(b, text):
    replies = []
    b._bridge_dm_reply = lambda parsed, *a, **k: replies.append(parsed)
    _receive(b, _lxm(text))
    assert [(r.contact_query, r.reply_text) for r in replies] == [
        ("BORG", "secret")]
    assert b.wire == [] and not b.notices


@pytest.mark.parametrize("lxm", [
    _lxm("ask @BORG about it"), _lxm("@BORG"), _lxm("73 all"),
    _lxm("@moc3 ACK!", source=MOC_GW,
         fields={"meshforge_source_network": "meshtastic"}),
    _lxm("[meshtastic ch2:!abc] @moc3 hi", source=MOC_GW),
])
def test_public_text_is_untouched_when_replies_are_off(b, lxm):
    b.config.meshcore.dm_replies_enabled = False
    _receive(b, lxm)
    assert b.wire and not b.notices


def test_the_name_reason_is_recordable():
    from gateway.dm_delivery import reason_word
    from gateway.node_address_refusal import NAME_REASON
    assert reason_word(NAME_REASON) == NAME_REASON
