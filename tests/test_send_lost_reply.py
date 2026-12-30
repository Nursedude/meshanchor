"""SEND-2: a lost radio reply ends as UNKNOWN.

Never sent twice, never called "not sent", and never moved to another radio.
Every sender is run against a real socket (``fake_radio``), and the copies the
radio TOOK are compared with what the sender claims.
"""
import socket
import subprocess
import sys
import termios
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("meshtastic.protobuf")

import gateway.meshtastic_protobuf_client as pc
from tests.fake_radio import FakeRadio, dead_port
from utils import tx_guard
from utils.radio_send import (NOT_SENT, SENT, UNKNOWN, SendResult, SendUnknown,
                              cli_result, raise_if_maybe_sent)

LOST = ("silent", "reset")
DM = "!11223344"


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch, tmp_path):
    from commands import messaging
    monkeypatch.setattr(messaging, "_get_db_path", lambda: tmp_path / "messages.db")
    from gateway.circuit_breaker import create_service_registry
    monkeypatch.setattr(pc, "_protobuf_circuit", create_service_registry(
        "send2", failure_threshold=50, recovery_timeout=60.0))
    send = pc.send_text_direct_with_id    # the senders' 5 s wait, made 1 s
    assert send.__defaults__[-1] == 5.0
    monkeypatch.setattr(send, "__defaults__", send.__defaults__[:-1] + (1.0,))
    import gateway.base_handler as bh     # "hi" from the last test is no copy
    monkeypatch.setattr(bh, "_rf_tx_registry", bh.RecentRfTxRegistry())


def _direct(port, **kw):
    with tx_guard.allow_targets(f"127.0.0.1:{port}"):
        return pc.send_text_direct_with_id("hi", host="127.0.0.1", port=port,
                                           tls=False, **kw)


def _aim(monkeypatch, port):
    """Point the senders that use the DEFAULT radio at ``port``."""
    real = pc.send_text_direct_with_id

    def aimed(text, **kw):
        kw.update(host="127.0.0.1", port=port, tls=False)
        with tx_guard.allow_targets(f"127.0.0.1:{port}"):
            return real(text, **kw)
    monkeypatch.setattr(pc, "send_text_direct_with_id", aimed)
    monkeypatch.setattr(pc, "send_text_direct", aimed)


# ── the one result ───────────────────────────────────────────────────

@pytest.mark.parametrize("mode,state,copies", [
    ("ok", SENT, 1), ("busy", NOT_SENT, 0),
    ("silent", UNKNOWN, 1), ("reset", UNKNOWN, 1),
    # it took the text and then said something that does not say so
    (408, UNKNOWN, 1), (500, UNKNOWN, 1), (502, UNKNOWN, 1), (504, UNKNOWN, 1)])
def test_the_result_matches_what_the_radio_took(mode, state, copies):
    with FakeRadio(mode) as r:
        got = _direct(r.port)
    assert (got.state, len(r.took)) == (state, copies)
    if copies:
        assert r.took[0].id == got.packet_id   # a later ACK can settle it


def test_a_radio_that_is_down_is_not_sent():
    assert _direct(dead_port()).state == NOT_SENT


def test_no_answer_to_the_tls_handshake_is_not_sent():
    """The text never left: only a wait AFTER the body went out is UNKNOWN."""
    with FakeRadio("silent") as r, tx_guard.allow_targets(f"127.0.0.1:{r.port}"):
        got = pc.send_text_direct_with_id("hi", host="127.0.0.1", port=r.port,
                                          tls=True)
    assert (got.state, r.took) == (NOT_SENT, [])


def test_the_result_refuses_to_be_a_yes_or_no():
    for r in (SendResult.sent(7), SendResult.not_sent("x"), SendResult.unknown("x", 7)):
        with pytest.raises(TypeError):
            bool(r)


# ── the gateway: queue row, copies, claims ───────────────────────────

def _gateway(port, **mesh):
    from gateway.config import GatewayConfig
    from gateway.mqtt_bridge_handler import MQTTBridgeHandler
    config = GatewayConfig()
    config.meshtastic.host, config.meshtastic.http_port = "127.0.0.1", port
    config.meshtastic.http_tls = False
    return MQTTBridgeHandler(
        config=config, node_tracker=MagicMock(), health=MagicMock(),
        stop_event=threading.Event(), stats={}, stats_lock=threading.Lock(),
        message_queue=MagicMock())


@pytest.fixture
def queue(tmp_path):
    from gateway.message_queue import PersistentMessageQueue
    q = PersistentMessageQueue(db_path=str(tmp_path / "q.db"))
    q.RETRY_DELAYS = [0, 0, 0]
    return q


def _run_queue(q, handler, port, dest=DM, passes=6):
    from gateway import bridge_trace as bt
    ends = []
    q.register_sender("meshtastic", handler.queue_send,
                      on_terminal=lambda p, outcome: ends.append(outcome))
    with bt.message(SimpleNamespace(source_id="!1"), "rns", planned="meshtastic"):
        mid = q.enqueue({"message": "hi", "destination": dest, "channel": 0},
                        "meshtastic", source="rns")
    with tx_guard.allow_targets(f"127.0.0.1:{port}"):
        for _ in range(passes):
            q.process_once()
    with q._get_connection() as conn:
        row = dict(conn.execute("SELECT status, retry_count FROM messages "
                                "WHERE id = ?", (mid,)).fetchone())
    return mid, row, ends


def _legs():
    from gateway import delivery_counters as dc
    return [leg for m in dc.get_singleton().snapshot()["traces"]["messages"][:1]
            for leg in m["legs"]]


def _leg_state():
    return [leg["state"] for leg in _legs()]


@pytest.mark.parametrize("dest", [DM, None])
@pytest.mark.parametrize("mode", LOST)
def test_gateway_queue_ends_unknown_after_one_copy(queue, mode, dest):
    with FakeRadio(mode) as r:
        h = _gateway(r.port)
        h._send_via_cli = MagicMock(return_value=True)
        mid, row, ends = _run_queue(queue, h, r.port, dest)
    assert r.texts == ["hi"] and r.reads == 0
    h._send_via_cli.assert_not_called()
    assert row == {"status": "unknown", "retry_count": 0} and ends == ["unknown"]
    assert _leg_state() == ["unknown"]
    stats = queue.get_stats()
    assert stats["unknown"] == stats["unknown_total"] == 1 and stats["dead_letter"] == stats["delivered"] == 0
    # nothing puts it back: not the stale sweep, not a late failure, not a copy
    assert queue.mark_failed(mid, "late") is False and queue.cleanup_stale() == 0
    assert queue.enqueue({"message": "hi", "destination": dest, "channel": 0},
                         "meshtastic", source="rns") is None


def test_a_late_ack_settles_an_unknown(queue):
    with FakeRadio("silent") as r:
        h = _gateway(r.port)
        h._ack_consumption_enabled = lambda: True
        _run_queue(queue, h, r.port)
        h._handle_routing_envelope(SimpleNamespace(
            routing_error_name=lambda: "NONE", request_id=r.took[0].id,
            from_node=int(DM[1:], 16)))
    assert _leg_state() == ["delivered"]


@pytest.mark.parametrize("mode", ["down", "busy"])
def test_gateway_queue_still_retries_what_was_not_sent(queue, mode):
    with FakeRadio("busy") as r:
        port = r.port if mode == "busy" else dead_port()
        h = _gateway(port)
        h._send_via_cli = MagicMock(return_value=False)
        _, row, ends = _run_queue(queue, h, port)
    assert row["status"] == "dead_letter" and ends == ["dropped"]
    assert h._send_via_cli.call_count == 3 and r.took == []


def test_gateway_never_uses_the_default_radio(monkeypatch):
    """Its own radio is down; the shared session client points at another."""
    with FakeRadio() as other:
        monkeypatch.setattr(pc, "_protobuf_client", pc.MeshtasticProtobufClient(
            pc.ProtobufTransportConfig(host="127.0.0.1", port=other.port, tls=False)))
        pc._protobuf_client._connected = True
        down = dead_port()
        h = _gateway(down)
        h._send_via_cli = MagicMock(return_value=False)
        with tx_guard.allow_targets(f"127.0.0.1:{down}", f"127.0.0.1:{other.port}"):
            assert h.send_text("hi", DM) is False
    assert (other.took, other.reads) == ([], 0)


def test_two_radios_cli_fallback_is_off():
    """The CLI only knows the first radio; the balancer may have picked the second."""
    down = dead_port()
    h = _gateway(down)
    h._load_balancer = SimpleNamespace(state=SimpleNamespace(value="active"),
                                       get_tx_port=lambda: down)
    h._send_via_cli = MagicMock(return_value=True)
    with tx_guard.allow_targets(f"127.0.0.1:{down}"):
        assert h.send_text("hi", DM) is False
    h._send_via_cli.assert_not_called()


@pytest.mark.parametrize("cli", [False, True])
def test_a_live_send_is_marked_unknown_then_settled(cli):
    """No queue row: the mark is the only record, and an ACK still settles it."""
    from gateway import bridge_trace as bt
    with FakeRadio("busy" if cli else "silent") as r:
        h = _gateway(r.port)
        h._ack_consumption_enabled = lambda: True
        h._send_via_cli = lambda *a: cli_result(None, "Sending text message").accepted()
        with bt.message(SimpleNamespace(source_id="!1"), "rns", planned="meshtastic"), \
                tx_guard.allow_targets(f"127.0.0.1:{r.port}"), pytest.raises(SendUnknown):
            h.send_text("hi", DM, source="rns")
    assert _leg_state() == ["unknown"]
    if not cli:
        h._handle_routing_envelope(SimpleNamespace(
            routing_error_name=lambda: "NONE", request_id=r.took[0].id,
            from_node=int(DM[1:], 16)))
        assert _leg_state() == ["delivered"]


@pytest.mark.parametrize("ingress", ["primary", "secondary"])
def test_mesh_bridge_unknown_row_holds_back_the_other_paths_copy(ingress, monkeypatch):
    import gateway.base_handler as bh
    from gateway._mesh_bridge_legs import queue_drop_witness
    monkeypatch.setattr(bh, "_rf_secondary_registry", bh.RecentRfTxRegistry())
    queue_drop_witness(ingress)({"content": "hi", "is_broadcast": True,
                                 "source_id": "!00000001"}, "unknown")
    far, near = bh.get_rf_tx_registry(), bh.get_secondary_rf_registry()
    if ingress == "primary":
        far, near = near, far
    assert far.seen_within("hi", 60) and not near.seen_within("hi", 60)


# ── mesh bridge, MQTT leg ────────────────────────────────────────────

def _leg(port):
    from gateway._mesh_bridge_mqtt import MQTTMeshInterface
    i = MQTTMeshInterface.__new__(MQTTMeshInterface)
    i._name = "B"
    i._config = SimpleNamespace(host="127.0.0.1", http_port=port,
                                tls_for_port=lambda p: False)
    return i


@pytest.mark.parametrize("mode", LOST)
def test_mesh_bridge_leg_lost_reply(mode):
    with FakeRadio(mode) as r, tx_guard.allow_targets(f"127.0.0.1:{r.port}"):
        with pytest.raises(SendUnknown):
            _leg(r.port).sendText("hi", DM)
    assert r.texts == ["hi"] and r.reads == 0


def test_mesh_bridge_forward_passes_unknown_to_its_queue():
    with pytest.raises(SendUnknown):
        _forward(SendUnknown(SendResult.unknown("no answer", 7)))


def test_mesh_bridge_leg_down_never_uses_the_other_leg(monkeypatch):
    with FakeRadio() as a:
        monkeypatch.setattr(pc, "_protobuf_client", pc.MeshtasticProtobufClient(
            pc.ProtobufTransportConfig(host="127.0.0.1", port=a.port, tls=False)))
        pc._protobuf_client._connected = True
        down = dead_port()
        with tx_guard.allow_targets(f"127.0.0.1:{down}", f"127.0.0.1:{a.port}"):
            assert _leg(down).sendText("hi", DM) is False
    assert (a.took, a.reads) == ([], 0)


# ── the people-facing senders ────────────────────────────────────────

@pytest.mark.parametrize("mode", LOST)
def test_map_message_endpoint(monkeypatch, mode):
    import io
    import json
    from utils.map_http_handler import MapRequestHandler
    h = MapRequestHandler.__new__(MapRequestHandler)
    body = json.dumps({"text": "hi", "destination": DM}).encode()
    h.headers, h.rfile = {"Content-Length": str(len(body))}, io.BytesIO(body)
    h._reject_if_untrusted = h._reject_cross_site_write = lambda: False
    h._get_radio_connection = MagicMock()
    said = []
    h._serve_json = lambda doc, status=200: said.append((status, doc))
    with FakeRadio(mode) as r:
        _aim(monkeypatch, r.port)
        h._handle_send_message()
    assert r.texts == ["hi"]
    h._get_radio_connection.assert_not_called()
    (status, doc), = said
    assert status == 504 and doc["state"] == "unknown" and doc["success"] is False


@pytest.mark.parametrize("mode", LOST)
def test_command_send_says_unknown_and_skips_the_cli(monkeypatch, mode):
    from commands import meshtastic as cmd
    cli = MagicMock()
    monkeypatch.setattr(cmd, "_run_command", cli)
    with FakeRadio(mode) as r:
        _aim(monkeypatch, r.port)
        res = cmd.send_message("hi", dest=DM)
    assert r.texts == ["hi"]
    cli.assert_not_called()
    assert not res.success and res.data["state"] == "unknown"
    assert res.data["packet_id"] == r.took[0].id


@pytest.mark.parametrize("via_gateway", [True, False])
def test_tui_send_stops_at_unknown(monkeypatch, via_gateway):
    from commands import messaging
    from commands.base import CommandResult
    lost = CommandResult.fail("no answer", data={"state": "unknown", "packet_id": 77})
    gw, direct = MagicMock(), MagicMock()
    gw.get_status.return_value = CommandResult.ok(
        data={"running": via_gateway, "meshtastic_connected": True})
    gw.send_to_meshtastic.return_value = lost
    direct.send_dm.return_value = lost
    monkeypatch.setattr(messaging, "cmd_gateway", gw)
    monkeypatch.setattr(messaging, "cmd_meshtastic", direct)
    res = messaging.send_message("hi", destination=DM, network="meshtastic")
    assert gw.send_to_meshtastic.call_count + direct.send_dm.call_count == 1
    assert res.data["state"] == "unknown" and res.data["delivered"] is None
    row = messaging.get_messages(limit=1).data["messages"][0]
    assert row["delivered"] is None


def test_gateway_command_carries_unknown(monkeypatch):
    from commands import gateway as cmd
    bridge = MagicMock()
    bridge.get_status.return_value = {"running": True, "meshtastic_connected": True}
    bridge.send_to_meshtastic.side_effect = SendUnknown(SendResult.unknown("x", 7))
    monkeypatch.setattr(cmd, "_get_bridge", lambda: bridge)
    res = cmd.send_to_meshtastic("hi", DM)
    assert not res.success and res.data == {"state": "unknown", "packet_id": 7}


# ── the CLI and the TCP fallback have a lost reply too ───────────────

@pytest.mark.parametrize("rc,out,state", [
    (0, "", SENT),
    (1, "Error connecting to localhost:[Errno 111]", NOT_SENT),
    (1, "Sending text message hi to !1\nAborting due to: broken pipe", UNKNOWN),
    (None, "Connected to radio", NOT_SENT),     # None = killed at its time limit
    (None, b"Sending text message hi", UNKNOWN)])
def test_cli_result(rc, out, state):
    assert cli_result(rc, out).state == state


@pytest.mark.parametrize("sending", [True, False])
@pytest.mark.parametrize("who", ["mqtt", "tcp", "command"])
def test_a_cli_killed_at_its_limit_is_judged_by_what_it_printed(
        tmp_path, monkeypatch, who, sending):
    """A real child that hangs, killed for real: its last words must reach us
    (a child holds its output back when nobody asks for it live)."""
    child = tmp_path / "slow_child.py"   # stands in for the CLI, which never runs
    child.write_text(f"import time\nprint('Connected to radio')\n"
                   + ("print('Sending text message hi to !1')\n" if sending else "")
                   + "time.sleep(60)\n")
    cli = "/no/such/meshtastic"
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda _cmd, **k: real(
        [sys.executable, str(child)], **dict(k, timeout=3)))
    down = dead_port()
    with patch("gateway.mqtt_bridge_handler.assert_tx_allowed"), \
            patch("gateway.meshtastic_handler.assert_tx_allowed"), \
            patch("commands.meshtastic.assert_cli_args_allowed"):
        if who == "command":
            from commands import meshtastic as cmd
            _aim(monkeypatch, down)
            monkeypatch.setattr(cmd, "_find_cli", lambda: cli)
            res = cmd.send_message("hi", dest=DM)
            assert not res.success and (res.data.get("state") == "unknown") is sending
            return
        if who == "mqtt":
            h = _gateway(down)
            h._find_cli = lambda: cli
        else:
            from gateway.meshtastic_handler import MeshtasticHandler
            h = MeshtasticHandler.__new__(MeshtasticHandler)
            h.config = SimpleNamespace(meshtastic=SimpleNamespace(host="127.0.0.1", port=down))
            monkeypatch.setattr("utils.cli.find_meshtastic_cli", lambda: cli)
        if sending:
            with pytest.raises(SendUnknown):
                h._send_via_cli("hi", DM)
        else:
            assert h._send_via_cli("hi", DM) is False


# ── the library's own writes: a failed write is NOT a lost reply ─────

def test_a_tcp_write_that_raises_left_no_complete_packet():
    """Why TCP mode keeps its retry. The real library on a real socket: every
    packet the peer can read whole belongs to a write that did not raise."""
    from meshtastic.protobuf import mesh_pb2
    from meshtastic.tcp_interface import TCPInterface
    with socket.create_server(("127.0.0.1", 0)) as srv:
        ours = socket.create_connection(srv.getsockname())
        peer, _ = srv.accept()
    ours.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 2048)
    ours.settimeout(0.2)
    iface = TCPInterface.__new__(TCPInterface)
    iface.socket, iface._wantExit = ours, True
    packet, whole = mesh_pb2.ToRadio(), 0
    packet.packet.decoded.payload = b"x" * 200
    with pytest.raises(OSError) as e:
        while whole < 10 ** 5:
            iface._sendToRadioImpl(packet)
            whole += 1
    raise_if_maybe_sent(e.value)                # does not raise: it is "not sent"
    ours.close()
    peer.settimeout(5)
    got = b""
    while (piece := peer.recv(65536)):
        got += piece
    peer.close()
    assert len(got) // (4 + packet.ByteSize()) == whole


def _forward(exc):
    from gateway.mesh_bridge import BridgedMeshMessage, MeshtasticPresetBridge
    b = MeshtasticPresetBridge.__new__(MeshtasticPresetBridge)
    b.bridge_config = SimpleNamespace(add_prefix=False)
    b._primary_downlink, b._stats_lock, b.stats = None, threading.Lock(), {"errors": 0}
    msg = MagicMock(spec=BridgedMeshMessage, is_broadcast=True, content="hi",
                    channel=0, destination_id=None)
    with patch("gateway.mesh_bridge.assert_iface_tx_allowed"):
        return b._forward_message(msg, MagicMock(sendText=MagicMock(side_effect=exc)),
                                  True, "secondary")


def test_only_a_usb_port_that_fails_after_the_write_is_unknown():
    from contextlib import contextmanager
    from utils.meshtastic_connection import MeshtasticConnectionManager
    drain = termios.error(5, "Input/output error")
    with pytest.raises(SendUnknown):
        _forward(drain)
    assert _forward(BrokenPipeError()) is False
    iface = MagicMock()

    @contextmanager
    def conn(**kw):
        yield iface
    m = MeshtasticConnectionManager.__new__(MeshtasticConnectionManager)
    m.with_connection = conn
    with patch("utils.meshtastic_connection.assert_iface_tx_allowed"):
        assert m.send_message("hi") is True
        iface.sendText.side_effect = BrokenPipeError()
        assert m.send_message("hi") is False
        iface.sendText.side_effect = drain
        with pytest.raises(SendUnknown):
            m.send_message("hi")
    m.with_connection = MagicMock(side_effect=OSError("refused"))
    assert m.send_message("hi") is False


@pytest.mark.parametrize("dest", [DM, None])
def test_gateway_on_a_usb_radio(queue, monkeypatch, dest):
    """No meshtasticd: the gateway holds the serial interface itself."""
    import gateway.base_handler as bh
    from gateway.meshtastic_handler import MeshtasticHandler
    h = MeshtasticHandler.__new__(MeshtasticHandler)
    h.config, h._connected, h._interface = MagicMock(), True, MagicMock()
    h.stats, h._stats_lock = {"errors": 0}, threading.Lock()
    h._ack_consumption_enabled = lambda: False
    h._interface.sendText.side_effect = termios.error(5, "Input/output error")
    with patch("gateway.meshtastic_handler.assert_iface_tx_allowed"), \
            patch("gateway.meshtastic_handler.dual_path_dedup_enabled", lambda c: False):
        with pytest.raises(SendUnknown):
            h.send_text("live", dest)
        assert bh.get_rf_tx_registry().seen_within("live", 60) is (dest is None)
        h._interface.sendText.reset_mock()
        _, row, _ = _run_queue(queue, h, 1, dest)
        assert h._interface.sendText.call_count == 1 and row["status"] == "unknown"
        h._interface.sendText.side_effect = BrokenPipeError()   # not written: retried
        assert h.send_text("live", dest) is False


# ── MeshAnchor only: a gateway with no radio sends through a peer's ──

def _egress(port, q=None):
    from gateway.rns_bridge import RNSMeshtasticBridge
    b = RNSMeshtasticBridge.__new__(RNSMeshtasticBridge)
    b._mesh_handler, b._persistent_queue = None, q
    b.stats, b._stats_lock = {"errors": 0}, threading.Lock()
    b.config = SimpleNamespace(
        bridge_mode="meshcore_bridge", meshtastic=SimpleNamespace(channel=0),
        meshtastic_egress=SimpleNamespace(enabled=True, host="127.0.0.1", port=port,
                                          tls=False, channel_index=2, want_ack=True))
    return b


@pytest.mark.parametrize("mode", LOST)
def test_egress_queue_row_ends_unknown_after_one_copy(queue, mode):
    with FakeRadio(mode) as r:
        b = _egress(r.port)
        h = SimpleNamespace(queue_send=b._queue_send_meshtastic_egress)
        _, row, ends = _run_queue(queue, h, r.port, None)
    assert r.texts == ["hi"]
    assert row == {"status": "unknown", "retry_count": 0} and ends == ["unknown"]
    assert _leg_state() == ["unknown"]


def test_egress_row_of_many_parts_retries_only_what_was_not_sent(queue):
    """a: answer lost, b: refused, c: sent. Only b may go out again."""
    b, tried = _egress(1, queue), []
    lost = SendUnknown(SendResult.unknown("no answer", 7))
    answers = {"a": [lost], "b": [False, True], "c": [True]}

    def send(text, *a, **k):
        tried.append(text)
        got = answers[text].pop(0)
        if got is lost:
            raise got
        return got
    b.send_to_meshtastic = send
    h = SimpleNamespace(queue_send=b._queue_send_meshtastic_egress)
    with patch("gateway.bridge_send_mixin.chunk_for_mesh",
               lambda m, **k: ["a", "b", "c"] if m == "hi" else [m]):
        _, row, _ = _run_queue(queue, h, 1, None)
    assert row["status"] == "unknown" and tried == ["a", "b", "c", "b"]
    assert _leg_state() == ["unknown"]


def test_a_live_egress_send_is_marked_unknown():
    from gateway import bridge_trace as bt
    with FakeRadio("silent") as r:
        with bt.message(SimpleNamespace(source_id="!1"), "meshcore", planned="meshtastic"), \
                tx_guard.allow_targets(f"127.0.0.1:{r.port}"), pytest.raises(SendUnknown):
            _egress(r.port).send_to_meshtastic("hi", source="meshcore")
    (leg,) = _legs()
    assert r.texts == ["hi"] and leg["state"] == "unknown"
    assert "timed out" in leg["reason"]


def test_a_direct_enqueue_that_ends_unknown_is_not_offered_again():
    b = _egress(1)
    b.send_to_meshtastic = MagicMock(
        side_effect=SendUnknown(SendResult.unknown("no answer", 7)))
    assert b.enqueue_message("hi", None) == "unknown"   # None = "send it yourself"


def test_a_live_usb_send_of_two_parts_is_not_shown_as_sent():
    """Part 1 went out, part 2 is unknown: the message must not read "sent"."""
    from gateway import bridge_trace as bt
    from gateway.meshtastic_handler import MeshtasticHandler
    h = MeshtasticHandler.__new__(MeshtasticHandler)
    h.config, h._connected, h._interface = MagicMock(), True, MagicMock()
    h.stats, h._stats_lock = {"errors": 0}, threading.Lock()
    h._ack_consumption_enabled = lambda: False
    h._interface.sendText.side_effect = [SimpleNamespace(id=5),
                                         termios.error(5, "Input/output error")]
    with bt.message(SimpleNamespace(source_id="!1"), "rns", planned="meshtastic"), \
            patch("gateway.meshtastic_handler.assert_iface_tx_allowed"):
        assert h.send_text("one", None, source="rns") is True
        with pytest.raises(SendUnknown):
            h.send_text("two", None, source="rns")
    (leg,) = _legs()
    assert leg["state"] == "unknown" and "USB port failed" in leg["reason"]


def _rns_to_mesh(answers):
    """The RNS to Meshtastic direct path, one part per answer."""
    b = _egress(1)
    b.health, b._requeue_failed_chunks = MagicMock(), MagicMock(return_value=True)
    b._requeue_failed_message = MagicMock()
    b._dual_path_dedup_on = lambda: False
    b._leg_source = lambda m: "rns"
    b.send_to_meshtastic = MagicMock(side_effect=answers)
    parts = [f"p{i}" for i in range(len(answers))]
    with patch("gateway._rns_bridge_xform.chunk_for_mesh", lambda *a, **k: parts):
        b._process_rns_to_mesh(SimpleNamespace(content="x", source_id="ab12", metadata={}))
    b._requeue_failed_message.assert_not_called()
    return b


def test_rns_to_mesh_unknown_part_is_never_requeued():
    lost = SendUnknown(SendResult.unknown("no answer", 7))
    b = _rns_to_mesh([True, lost])
    b._requeue_failed_chunks.assert_not_called()
    assert b.stats["rns_to_mesh_unknown"] == 1 and b.stats["errors"] == 0
    assert "messages_rns_to_mesh" not in b.stats     # not counted as delivered
    b = _rns_to_mesh([lost, False])                  # only the refused part is owed
    assert b._requeue_failed_chunks.call_args.args[0] == ["p1"]


def test_meshcore_to_mesh_unknown_still_reaches_rns():
    b = _egress(1)
    b.health, b._notify_message = MagicMock(), MagicMock()
    b.config.rns = SimpleNamespace(get_lxmf_destinations=lambda: ["ab" * 16])
    b.meshtastic_path_available, b._connected_rns = (lambda: True), True
    b._lxmf_source = object()
    b.send_to_meshtastic = MagicMock(
        side_effect=SendUnknown(SendResult.unknown("no answer", 7)))
    b.send_to_rns = MagicMock(return_value=True)
    b._process_meshcore_to_bridge(SimpleNamespace(
        source_id="ab", content="hi", is_broadcast=True, metadata={}))
    b.send_to_rns.assert_called_once()
    assert b.stats["errors"] == 0 and "messages_meshcore_to_mesh" not in b.stats


def test_a_refusal_cannot_reopen_an_unknown_row(queue):
    queue.register_sender("meshtastic", lambda p: True)
    mid = queue.enqueue({"message": "hi", "destination": None}, "meshtastic")
    assert queue.mark_unknown(mid, "no answer") and not queue.mark_refused(mid, "late")


def test_unknown_receipt_is_not_reported_as_failed(caplog):
    b = _egress(1)
    b._mesh_handler = MagicMock()
    b._mesh_handler.send_text.side_effect = SendUnknown(SendResult.unknown("no answer", 7))
    assert b._emit_ack_to_origin("m1", origin_network="meshtastic",
                                 origin_address=DM, kind="delivered") is False
    assert "unknown" in caplog.text and "failed" not in caplog.text
