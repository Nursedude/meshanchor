"""CS-1 outward feed: one publish-only client to a community CoreScope.

The operator's requirement (2026-12-26): the feed must never cut us off from
our own fleet. So these run the real feed against a fake server that accepts,
refuses the login, hangs, never acknowledges, floods or sends junk, and ask
the same thing: did the radio callback return at once, and did the local
broker still get the packet?
"""

import json
import os
import shutil
import socket
import ssl
import stat
import struct
import subprocess
import threading
import time
from dataclasses import asdict
from types import SimpleNamespace

import pytest

import gateway.meshcore_feed as feed_mod
from gateway.config import MeshCoreConfig
from gateway.meshcore_feed import (FEED_STATES, CommunityFeed, feed_line,
                                   open_feed, read_login, save_login)
from tests.test_meshcore_observer import (KEY, _bare_handler, _event_payload,
                                          _EventType, _FakeMeshCore,
                                          _FakePublisher, _fire)

LOGIN = {"username": "obs", "password": "pw"}
QUICK = dict(io_timeout_s=0.5, retry_s=(0.05, 0.1))
FAST_S = 0.25           # the radio loop's budget for one packet, generous


def _wait(pred, timeout=8.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


class FakeServer:
    """A few bytes of MQTT 3.1.1. ``mode``: ok, refuse, hang (no CONNACK), deaf
    (CONNACK, then never reads), noack (reads, never acknowledges), or bytes to
    send right after the CONNACK."""

    def __init__(self, mode="ok", tls=None):
        self.tls = tls
        self.mode, self.connects, self.packets, self.other = mode, [], [], []
        self.tls_hellos = self.pings = 0
        self.mute = False
        self._socks = []
        self._srv = socket.create_server(("127.0.0.1", 0))
        self.port = self._srv.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                s, _ = self._srv.accept()
            except OSError:
                return
            self._socks.append(s)
            threading.Thread(target=self._serve, args=(s,), daemon=True).start()

    @staticmethod
    def _read(s, n):
        out = b""
        while len(out) < n:
            got = s.recv(n - len(out))
            if not got:
                raise ConnectionError
            out += got
        return out

    def _serve(self, s):
        try:
            if self.tls:
                s = self.tls.wrap_socket(s, server_side=True)
                self._socks.append(s)
            while True:
                head = self._read(s, 1)[0]
                if head == 0x16 and not self.connects:   # a TLS hello: a plain
                    self.tls_hellos += 1                 # broker hangs up on it
                    s.close()
                    return
                size, shift = 0, 0
                while True:
                    b = self._read(s, 1)[0]
                    size |= (b & 127) << shift
                    shift += 7
                    if not b & 128:
                        break
                body = self._read(s, size)
                kind = head >> 4
                if kind == 1:
                    self.connects.append(body)
                    if self.mode == "hang":
                        continue
                    s.sendall(bytes([0x20, 2, 0, 5 if self.mode == "refuse" else 0]))
                    if self.mode == "refuse":
                        s.close()
                        return
                    if self.mode == "deaf":
                        return              # socket stays open, never read again
                    if isinstance(self.mode, bytes):
                        s.sendall(self.mode)
                elif kind == 3:
                    n = struct.unpack(">H", body[:2])[0]
                    mid = body[2 + n:4 + n]
                    self.packets.append((body[2:2 + n].decode(), body[4 + n:], head))
                    if self.mode != "noack":
                        s.sendall(b"\x40\x02" + (b"\xff\xff" if self.mode == "wrongmid" else mid))
                elif kind == 12:
                    self.pings += 1
                    if self.mute:
                        continue
                    s.sendall(b"\xd0\x00")
                else:
                    self.other.append(kind)
        except (OSError, ConnectionError):
            pass

    def drop_all(self):
        for s in self._socks:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            s.close()
        self._socks = []

    def close(self):
        try:
            self._srv.shutdown(socket.SHUT_RDWR)   # wakes accept(), really closes
        except OSError:
            pass
        self._srv.close()
        self.drop_all()


@pytest.fixture
def server():
    made = []

    def make(mode="ok", tls=None):
        s = FakeServer(mode, tls)
        made.append(s)
        return s
    yield make
    for s in made:
        s.close()


@pytest.fixture
def feeds():
    made = []
    yield made
    for f in made:
        f.stop()


def _cfg(port, **kw):
    base = dict(observer_enabled=True, observer_iata="ITO", feed_enabled=True,
                feed_host="127.0.0.1", feed_port=port, feed_tls=False)
    base.update(kw)
    return SimpleNamespace(**base)


def _open(cfg, feeds, **kw):
    f, why = open_feed(cfg, login=LOGIN, **{**QUICK, **kw})
    assert f is not None, why
    feeds.append(f)
    return f


# ── it delivers, and only sends ───────────────────────────────────────────

def test_a_packet_reaches_the_server_once_not_retained_and_nothing_is_subscribed(server, feeds):
    srv = server()
    f = _open(_cfg(srv.port), feeds)
    f.offer("meshcore/ITO/AA/packets", {"raw": "00ff"})
    assert _wait(lambda: srv.packets and f.snapshot()["acked"] == 1)
    (topic, payload, head), = srv.packets
    assert topic == "meshcore/ITO/AA/packets" and json.loads(payload) == {"raw": "00ff"}
    assert head & 0x0F == 2                 # QoS 1, not retained, not a dup
    assert srv.other == []                  # 8 = SUBSCRIBE never appears
    assert f.snapshot()["state"] == "ok"
    assert b"obs" in srv.connects[0]


def test_connected_with_nothing_sent_is_never_called_ok(server, feeds):
    f = _open(_cfg(server().port), feeds)
    assert _wait(lambda: f.snapshot()["state"] == "never")


# ── it can fail without touching us ───────────────────────────────────────

def _handler_with(cfg, feed):
    mc, pub = _FakeMeshCore(), _FakePublisher()
    h = _bare_handler(enabled=True, mc=mc)
    h.config = SimpleNamespace(meshcore=cfg)
    h._feed = feed
    h._feed_cfg_read = True
    h._init_observer(_EventType, publisher=pub)
    return h, mc, pub


FLOOD = b"".join(b"\x34\x80\x80\x04" + b"\x00\x01t" + struct.pack(">H", i) + b"x" * 65531
                 for i in range(1, 40))      # QoS 2, never released
JUNK = {"flood": FLOOD, "qos0": b"\x30\x04\x00\x01tx", "short_publish": b"\x30\x01\x00",
        "short_suback": b"\x90\x01\x00", "huge_length": b"\x30\xff\xff\xff\x7f",
        "not_mqtt": b"HTTP/1.1 400\r\n\r\n", "stray_puback": b"\x40\x02\x00\x09"}


@pytest.mark.parametrize("mode,states", [
    ("refuse", {"login_refused"}), ("hang", {"connecting", "unreachable"}),
    ("closed", {"unreachable"}), ("deaf", {"never", "down"}), ("noack", {"never", "down"}),
    *[(k, {"never", "down"}) for k in JUNK]])
def test_a_bad_server_never_slows_the_radio_or_the_local_broker(server, feeds, mode, states):
    srv = server(JUNK.get(mode, "ok" if mode == "closed" else mode))
    if mode == "closed":
        srv.close()
    cfg = _cfg(srv.port)
    f = _open(cfg, feeds, queue_max=20)
    h, mc, pub = _handler_with(cfg, f)
    assert _wait(lambda: f.snapshot()["state"] in states), f.snapshot()

    slowest, seen, threads = 0.0, set(), threading.active_count()
    for _ in range(150):
        t = time.monotonic()
        _fire(mc, _event_payload())
        slowest = max(slowest, time.monotonic() - t)
        seen.add(f.snapshot()["state"])
        time.sleep(0.005)

    assert slowest < FAST_S
    assert len(pub.sent) == 150             # every packet still went to OUR broker
    snap = h.observer_snapshot()
    assert snap["state"] == "ok" and snap["queued"] == 150
    if mode not in JUNK:                    # junk may let one through first; that one IS acked
        assert seen <= states and f.snapshot()["acked"] == 0
    fs = f.snapshot()
    in_flight = 150 - fs["acked"] - fs["waiting"] - sum(fs["dropped"].values())
    assert in_flight in (0, 1)              # every packet is accounted for
    assert fs["waiting"] <= 20
    assert f._worker.is_alive() and threading.active_count() <= threads + 3


def test_a_server_that_never_acknowledges_is_never_ok_and_every_loss_is_counted(server, feeds):
    srv = server("noack")
    f = _open(_cfg(srv.port), feeds, io_timeout_s=0.1)
    seen = set()
    for _ in range(40):
        f.offer("t", {"raw": "00"})
        seen.add(f.snapshot()["state"])
        time.sleep(0.02)
    s = f.snapshot()
    assert "ok" not in seen and s["acked"] == 0 and s["dropped"]["unacknowledged"] >= 2
    assert s["last_error"] == "the server stopped answering"
    assert "stopped answering" in feed_line(_view(s))[1]


def test_ok_belongs_to_this_connection_not_to_an_earlier_one(server, feeds):
    srv = server()
    f = _open(_cfg(srv.port), feeds)
    f.offer("t", {"raw": "00"})
    assert _wait(lambda: f.snapshot()["state"] == "ok")
    srv.mode = "noack"
    srv.drop_all()
    assert _wait(lambda: len(srv.connects) == 2)
    assert _wait(lambda: f.snapshot()["state"] == "never")


def test_an_idle_link_is_kept_alive_and_a_silent_death_is_noticed(server, feeds):
    srv = server()
    f = _open(_cfg(srv.port), feeds, ping_every_s=0.1)
    assert _wait(lambda: srv.pings >= 1)
    assert f.snapshot()["state"] == "never" and f.snapshot()["disconnects"] == 0
    srv.mute = True
    assert _wait(lambda: f.snapshot()["disconnects"] >= 1)


def test_a_dead_worker_says_so(feeds, monkeypatch):
    monkeypatch.setattr(CommunityFeed, "_run", lambda self: None)
    f = _open(_cfg(1), feeds)
    f._worker.join(2)
    assert f.snapshot()["state"] == "worker_dead"


def test_a_feed_that_raises_is_counted_and_the_local_packet_still_goes(feeds):
    class Broken:
        def offer(self, *a):
            raise RuntimeError("boom")

        def snapshot(self):
            return {"state": "ok"}

        def stop(self):
            pass
    h, mc, pub = _handler_with(_cfg(1), Broken())
    _fire(mc, _event_payload())
    assert len(pub.sent) == 1
    assert h.feed_snapshot()["offer_errors"] == 1
    assert h.observer_snapshot()["state"] == "ok"


def test_the_feed_gets_the_packet_even_when_our_own_broker_is_down():
    got = []
    fake = SimpleNamespace(offer=lambda t, b: got.append(t), stop=lambda: None,
                           snapshot=lambda: {"state": "ok"})
    mc = _FakeMeshCore()
    h = _bare_handler(enabled=True, mc=mc)
    h.config = SimpleNamespace(meshcore=_cfg(1))
    h._feed, h._feed_cfg_read = fake, True
    h._init_observer(_EventType, publisher=_FakePublisher(error=ConnectionError("x")))
    _fire(mc, _event_payload())
    assert got == [f"meshcore/ITO/{KEY}/packets"]
    assert h.observer_snapshot()["state"] == "failing"


# ── it recovers, and does not replay old news ─────────────────────────────

def test_it_reconnects_after_a_drop_and_sends_again(server, feeds):
    srv = server()
    f = _open(_cfg(srv.port), feeds)
    f.offer("t/1", {"raw": "00"})
    assert _wait(lambda: len(srv.packets) == 1)
    srv.drop_all()
    assert _wait(lambda: len(srv.connects) == 2)
    f.offer("t/2", {"raw": "01"})
    assert _wait(lambda: len(srv.packets) == 2)
    assert f.snapshot()["disconnects"] == 1


def test_packets_too_old_to_send_are_dropped_and_counted(server, feeds):
    srv = server("hang")
    f = _open(_cfg(srv.port), feeds, max_age_s=0.1)
    f.offer("t", {"raw": "00"})
    time.sleep(0.2)
    f.offer("t", {"raw": "01"})
    s = f.snapshot()
    assert s["dropped"]["expired"] == 1 and s["waiting"] == 1


@pytest.mark.parametrize("mode", ["ok", "hang"])
def test_stop_returns_at_once_and_ends_the_thread(server, mode):
    srv = server(mode)
    f, _ = open_feed(_cfg(srv.port), login=LOGIN)       # the real 10 s timeout
    assert _wait(lambda: srv.connects)
    t = time.monotonic()
    f.stop()
    assert time.monotonic() - t < FAST_S
    assert _wait(lambda: not f._worker.is_alive(), timeout=3)


def test_stop_during_a_slow_connect_returns_at_once_and_never_logs_in(server, monkeypatch):
    srv, real, inside = server(), socket.create_connection, threading.Event()

    def slow(*a, **kw):
        inside.set()
        time.sleep(1)
        return real(*a, **kw)
    monkeypatch.setattr(feed_mod.socket, "create_connection", slow)
    f, _ = open_feed(_cfg(srv.port), login=LOGIN)
    assert inside.wait(3)
    t = time.monotonic()
    f.stop()
    assert time.monotonic() - t < FAST_S
    assert _wait(lambda: not f._worker.is_alive(), timeout=4)
    assert srv.connects == []


# ── configuration: off by default, refused when it cannot be meant ────────

def test_the_feed_is_off_by_default_and_a_non_bool_cannot_switch_it_on():
    c = MeshCoreConfig()
    assert (c.feed_enabled, c.feed_host, c.feed_tls) == (False, "", False)
    c = MeshCoreConfig(feed_enabled="true")
    assert c.feed_enabled is False
    f, why = open_feed(c, login=LOGIN)
    assert f is None and why["state"] == "config_error" and "feed_enabled" in why["reason"]


def test_a_tls_setting_we_cannot_read_never_means_unencrypted():
    c = MeshCoreConfig(observer_enabled=True, observer_iata="ITO", feed_enabled=True,
                       feed_host="h.example", feed_tls="true")
    f, why = open_feed(c, login=LOGIN)
    assert f is None and why["state"] == "config_error" and "feed_tls" in why["reason"]
    # A save writes feed_tls=false as if it were meant: the feed goes off with it.
    assert asdict(c)["feed_enabled"] is False


@pytest.mark.parametrize("change,state", [
    ({"feed_enabled": False}, "disabled"),
    ({"observer_enabled": False}, "observer_off"),
    ({"observer_iata": "ito"}, "config_error"),
    ({"feed_host": ""}, "config_error"),
    ({"feed_host": "bad host"}, "config_error"),
    ({"feed_host": "mqtt://x"}, "config_error"),
    ({"feed_host": "a..b"}, "config_error"),
    ({"feed_host": "x" * 64 + ".net"}, "config_error"),
    ({"feed_port": 0}, "config_error"),
    ({"feed_port": True}, "config_error"),
    ({"feed_port": "1884"}, "config_error"),
])
def test_what_cannot_be_meant_opens_nothing_and_says_why(change, state):
    f, why = open_feed(_cfg(1884, **change), login=LOGIN)
    assert f is None and why["state"] == state


def test_no_login_opens_nothing(monkeypatch):
    monkeypatch.setattr(feed_mod, "read_login", lambda path=None: (None, "no login saved"))
    f, why = open_feed(_cfg(1884))
    assert f is None and why == {"state": "no_login", "reason": "no login saved"}


def test_tls_on_against_a_plain_server_fails_and_never_falls_back(server, feeds):
    srv = server()
    f = _open(_cfg(srv.port, feed_tls=True), feeds)
    f.offer("t", {"raw": "00"})
    assert _wait(lambda: f.snapshot()["state"] == "unreachable")
    assert srv.tls_hellos >= 1              # it did try, with TLS
    assert srv.connects == [] and srv.packets == []


@pytest.fixture(scope="module")
def cert(tmp_path_factory):
    if not shutil.which("openssl"):
        pytest.skip("no openssl to make a test certificate")
    d = tmp_path_factory.mktemp("cert")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt",
                    "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2",
                    "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                    "-keyout", str(d / "k"), "-out", str(d / "c")],
                   check=True, capture_output=True, timeout=30)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(d / "c", d / "k")
    return ctx, str(d / "c")


def test_tls_refuses_a_certificate_nobody_vouches_for(server, feeds, cert):
    srv = server(tls=cert[0])
    f = _open(_cfg(srv.port, feed_host="localhost", feed_tls=True), feeds)
    assert _wait(lambda: f.snapshot()["state"] == "unreachable")
    assert "Cert" in f.snapshot()["reason"] and srv.connects == []


@pytest.mark.parametrize("host,works", [("localhost", True), ("127.0.0.1", False)])
def test_tls_delivers_to_the_right_name_only(server, feeds, cert, monkeypatch, host, works):
    real = ssl.create_default_context
    monkeypatch.setattr(feed_mod.ssl, "create_default_context", lambda: real(cafile=cert[1]))
    srv = server(tls=cert[0])
    f = _open(_cfg(srv.port, feed_host=host, feed_tls=True), feeds, ping_every_s=0.1)
    f.offer("t", {"raw": "00"})
    if works:
        assert _wait(lambda: srv.packets and f.snapshot()["state"] == "ok")
        time.sleep(1.5)                     # idle: session tickets are not a message
        s = f.snapshot()
        assert (s["state"], s["disconnects"], s["tls"]) == ("ok", 0, True)
    else:
        assert _wait(lambda: f.snapshot()["state"] == "unreachable")
        assert srv.connects == []


# ── the login file ────────────────────────────────────────────────────────

def test_the_login_is_private_on_disk_and_never_in_status_or_log(tmp_path, server, feeds, caplog):
    p = tmp_path / "login.json"
    p.write_text("{}")
    os.chmod(p, 0o664)
    save_login("obs-user", "s3cret-pw", path=p)
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    login, why = read_login(p)
    assert login == {"username": "obs-user", "password": "s3cret-pw"} and why == ""
    f, _ = open_feed(_cfg(server("refuse").port), login=login)
    feeds.append(f)
    assert _wait(lambda: f.snapshot()["state"] == "login_refused")
    said = json.dumps(f.snapshot()) + caplog.text
    assert "s3cret-pw" not in said and "obs-user" not in said


@pytest.mark.parametrize("text", ["", "[]", "{}", '{"username": 1, "password": "x"}',
                                  '{"username": "", "password": "x"}'])
def test_an_unreadable_login_is_a_reason_not_a_crash(tmp_path, text):
    p = tmp_path / "login.json"
    p.write_text(text)
    login, why = read_login(p)
    assert login is None and why


# ── what the operator reads ───────────────────────────────────────────────

def _view(feed, faults=()):
    return SimpleNamespace(raw={"state": "ok", "feed": feed}, context={"faults": list(faults)})


def test_every_state_has_a_line_and_only_ok_reads_ok():
    for state in FEED_STATES:
        tone, line = feed_line(_view({"state": state, "acked": 3, "last_acked_age_s": 5}))
        assert line and (tone == "ok") == (state == "ok"), state


def test_a_stale_daemon_or_an_unknown_state_is_unknown():
    ok = {"state": "ok", "acked": 3, "last_acked_age_s": 5}
    assert feed_line(_view(ok, faults=["STALE (9m old)"]))[0] == "unknown"
    assert feed_line(_view({"state": "wat"}))[0] == "unknown"
    assert feed_line(_view(None))[0] == "unknown"
    assert feed_line(SimpleNamespace(raw=None, context={}))[0] == "unknown"
    assert feed_line(_view({"state": "ok"}))[0] == "unknown"


def test_the_ok_line_does_not_claim_storage():
    _, line = feed_line(_view({"state": "ok", "acked": 3, "last_acked_age_s": 5}))
    assert "storage unproven" in line


def test_the_feed_status_crosses_to_the_status_file(feeds):
    from gateway.meshcore_observer_status import observer_status_for
    h, _, _ = _handler_with(_cfg(1), SimpleNamespace(
        offer=lambda *a: None, stop=lambda: None, snapshot=lambda: {"state": "down"}))
    out = observer_status_for(SimpleNamespace(_meshcore_handler=h))
    assert out["state"] == "never" and out["feed"]["state"] == "down"


def test_disconnect_stops_the_feed_and_a_reconnect_opens_a_new_one(monkeypatch):
    import gateway.meshcore_observer_mixin as mixin
    stopped, opened = [], []

    def fake_open(cfg):
        opened.append(1)
        return SimpleNamespace(offer=lambda *a: None, stop=lambda: stopped.append(1),
                               snapshot=lambda: {"state": "never"}), {}
    monkeypatch.setattr(mixin, "open_feed", fake_open)
    h = _bare_handler(enabled=True)
    h.config = SimpleNamespace(meshcore=_cfg(1))
    h._init_observer(_EventType, publisher=_FakePublisher())
    h._init_observer(_EventType, publisher=_FakePublisher())
    assert len(opened) == 1                 # a radio reconnect keeps the one feed
    h._stop_feed()
    assert stopped == [1]
    h._init_observer(_EventType, publisher=_FakePublisher())
    assert len(opened) == 2


def test_the_handlers_own_disconnect_stops_the_feed():
    from gateway.meshcore_handler import MeshCoreHandler
    stopped = []
    h = MeshCoreHandler.__new__(MeshCoreHandler)
    h._feed, h._meshcore, h._loop, h._subscriptions = SimpleNamespace(
        stop=lambda: stopped.append(1)), None, None, []
    h._notify_status = lambda *a: None
    h.disconnect()
    assert stopped == [1]


def test_before_the_radio_connects_an_enabled_feed_does_not_read_off():
    h = _bare_handler(enabled=True)
    h.config = SimpleNamespace(meshcore=_cfg(1))
    assert h.feed_snapshot() == {"state": "not_started"}
    h.config = SimpleNamespace(meshcore=_cfg(1, feed_enabled=False))
    assert h.feed_snapshot() == {"state": "disabled"}


def test_a_broken_feed_status_never_hides_the_observers_own_word():
    from gateway.meshcore_observer_status import observer_status_for

    def boom():
        raise RuntimeError("x")
    out = observer_status_for(SimpleNamespace(_meshcore_handler=SimpleNamespace(
        observer_snapshot=lambda: {"state": "ok"}, feed_snapshot=boom)))
    assert out["state"] == "ok" and out["feed"]["state"] == "unobservable"


# ── the protocol, pinned (Fable r2 mutation survivors) ────────────────────

def test_stop_never_strips_tls_from_a_live_link(server, cert, monkeypatch):
    real = ssl.create_default_context
    monkeypatch.setattr(feed_mod.ssl, "create_default_context", lambda: real(cafile=cert[1]))
    srv = server(tls=cert[0])
    f, _ = open_feed(_cfg(srv.port, feed_host="localhost", feed_tls=True), login=LOGIN)
    assert _wait(lambda: f.snapshot()["state"] == "never")
    stripped = []
    monkeypatch.setattr(ssl.SSLSocket, "shutdown", lambda self, how: stripped.append(1))
    f.stop()
    assert _wait(lambda: not f._worker.is_alive(), timeout=3)
    assert stripped == []


def test_stop_wakes_a_stalled_tls_handshake():
    srv = socket.create_server(("127.0.0.1", 0))        # accepts, never answers
    f, _ = open_feed(_cfg(srv.getsockname()[1], feed_tls=True), login=LOGIN)
    assert _wait(lambda: isinstance(f._sock, ssl.SSLSocket))
    f.stop()
    assert _wait(lambda: not f._worker.is_alive(), timeout=3)      # not the 10 s timeout
    srv.close()


def test_a_missing_tls_setting_means_tls(server, feeds):
    srv = server()
    cfg = _cfg(srv.port)
    del cfg.feed_tls
    assert _open(cfg, feeds).snapshot()["tls"] is True
    assert _wait(lambda: srv.tls_hellos >= 1) and srv.connects == []


def test_an_acknowledgement_for_another_packet_is_not_ours(server, feeds):
    f = _open(_cfg(server("wrongmid").port), feeds)
    f.offer("t", {"raw": "00"})
    assert _wait(lambda: f.snapshot()["dropped"]["unacknowledged"] == 1)
    assert f.snapshot()["acked"] == 0


def _offline(**kw):
    return CommunityFeed("h.example", 1, LOGIN, tls=False, **{**QUICK, **kw})


def _with_answer(data, **kw):
    f = _offline(**kw)
    f._sock, far = socket.socketpair()
    far.sendall(data)
    return f, far


@pytest.mark.parametrize("data,why", [(b"\x20\x02\x00\x03", "refused the connection"),
                                      (b"\x20\x02\x00\x05", "code 5"),
                                      (b"\xd0\x00", "do not accept")])
def test_only_a_zero_connack_opens_the_link(monkeypatch, data, why):
    near, far = socket.socketpair()
    far.sendall(data)
    monkeypatch.setattr(feed_mod.socket, "create_connection", lambda *a, **kw: near)
    with pytest.raises(feed_mod.LinkError, match=why):
        _offline()._open()


def test_a_dribbling_server_gets_one_deadline_not_one_per_byte():
    f, far = _with_answer(b"", io_timeout_s=0.3)

    def dribble():
        for b in b"\x20\x02\x00\x00":
            time.sleep(0.2)
            try:
                far.sendall(bytes([b]))
            except OSError:
                return
    threading.Thread(target=dribble, daemon=True).start()
    with pytest.raises(feed_mod.LinkError, match="stopped answering"):
        f._answer(0x20)


def test_packet_ids_skip_zero_and_the_hello_asks_for_a_clean_session():
    f, far = _with_answer(b"\x40\x02\x00\x01")
    f._mid = 65535
    f._publish("t", {})
    assert f._mid == 1 and f._acked == 1
    assert f._hello[2:10] == b"\x00\x04MQTT\x04\xc2"
    assert f._hello[14:].split(b"\x00\x03obs")[0].isalnum()


def test_retries_slow_down_even_when_each_link_acknowledges_one(monkeypatch):
    f, waits = _offline(retry_s=(1.0, 8.0)), []

    def serve():
        f._acked += 1
        raise RuntimeError("anything at all")

    def wait_for(pred, timeout):
        waits.append(timeout)
        f._stop = len(waits) == 5
    monkeypatch.setattr(f, "_open", lambda: None)
    monkeypatch.setattr(f, "_serve", serve)
    monkeypatch.setattr(f._cond, "wait_for", wait_for)
    f._run()                                # returns: no exception ends it early
    assert waits == [1.0, 2.0, 4.0, 8.0, 8.0]
    assert f._disconnects == 5 and f._reason == "RuntimeError"


def test_a_failed_connect_is_not_a_disconnect_and_no_socket_is_left(server, feeds):
    srv = server("refuse")
    f = _open(_cfg(srv.port), feeds)
    before = len(os.listdir("/proc/self/fd"))
    assert _wait(lambda: len(srv.connects) >= 15)
    assert f.snapshot()["disconnects"] == 0
    assert len(os.listdir("/proc/self/fd")) <= before + 4


def test_a_tls_record_without_data_is_not_a_message():
    f, far = _with_answer(b"x")

    class Tls:
        fileno = f._sock.fileno
        settimeout = f._sock.settimeout

        def pending(self):
            return 0

        def recv(self, n):
            raise ssl.SSLWantReadError
    real, f._sock = f._sock, Tls()
    assert f._readable() is False
    real.close()
