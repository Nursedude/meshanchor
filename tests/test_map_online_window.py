"""A MESHTASTIC node on the :5000 map is online for firmware's 2 h, whichever
path it came by (operator 2026-12-21: "2 hour window for all" maps; agreed
scope: Meshtastic nodes only). Port of MeshForge 940ada70.

Every other network keeps its own window: RNS 30 min, AREDN 60 min, MeshCore
as its own source judged it. The gateway tracker's window is not touched; the
map re-judges a tracker feature from that node's own heard time.
"""
import json
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from utils import _map_last_known_cache as lkc
from utils import map_data_collector as mdc
from utils.common import SettingsManager
from utils.map_data_collector import MapDataCollector

ROOT = Path(__file__).resolve().parents[1]
WINDOW_S = 7200
HALF_H, THREE_H = 30 * 60, 3 * 3600


@pytest.fixture
def make(tmp_path, monkeypatch):
    """A collector on tmp paths whose every source is dark until a test feeds
    it: no socket, no rnsd, no radio, no operator settings."""
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    monkeypatch.setattr("utils.common.CONFIG_DIR", cfg)
    monkeypatch.setattr(mdc, "get_real_user_home", lambda: tmp_path / "home")

    def _make(saved=None):
        if saved is not None:
            (cfg / "map_settings.json").write_text(json.dumps(saved))
        c = MapDataCollector(cache_dir=tmp_path / "cache", enable_history=False)
        for name in ("_collect_meshcore", "_collect_unified_tracker", "_collect_meshtasticd",
                     "_collect_mqtt", "_collect_node_tracker", "_collect_aredn",
                     "_collect_rns_direct", "_collect_meshcore_public",
                     "_collect_meshforge_maps", "_collect_direct_radio"):
            setattr(c, name, lambda: [])
        c._collect_meshcore_self = lambda: None
        c._meshtasticd_present = lambda: True
        return c
    return _make


def _feature(nid="!aaaa0001", network="meshtastic", **props):
    return {"type": "Feature",
            "geometry": {"type": "Point", "coordinates": [-155.2, 19.43]},
            "properties": {"id": nid, "name": nid, "network": network, **props}}


def _by_id(geo):
    return {f["properties"]["id"]: f["properties"] for f in geo["features"]}


# --- the number, and where it comes from -------------------------------------

def test_the_window_is_firmwares_and_equals_meshforges():
    """The two maps must agree. This is MeshAnchor's half of the pin: the same
    number, from the same firmware line, as FIRMWARE_ONLINE_WINDOW_S in
    MeshForge's map_data_collector.py (pinned there by its own
    tests/test_map_online_window.py). CI has no MeshForge checkout.

    Source: meshtastic/firmware v2.7.26.54e0d8d src/mesh/NodeDB.cpp:1692
        #define NUM_ONLINE_SECS (60 * 60 * 2) // 2 hrs to consider someone offline
    """
    assert mdc.FIRMWARE_ONLINE_WINDOW_S == 60 * 60 * 2
    assert MapDataCollector.DEFAULT_MESHTASTIC_THRESHOLD_MINUTES * 60 == 60 * 60 * 2
    src = (ROOT / "src/utils/map_data_collector.py").read_text(encoding="utf-8")
    assert "v2.7.26.54e0d8d src/mesh/NodeDB.cpp:1692" in src
    assert "NUM_ONLINE_SECS (60 * 60 * 2)" in src


def test_fresh_install_uses_two_hours(make):
    assert make().get_source_threshold_seconds("meshtastic") == WINDOW_S


@pytest.mark.parametrize("source,seconds", [("rns", 1800), ("aredn", 3600), ("meshcore", 900)])
def test_other_networks_windows_did_not_move(make, source, seconds):
    # meshcore owns no default: it falls to the global one, which therefore stays 15
    c = make()
    assert c.get_source_threshold_seconds(source) == seconds
    now = time.time()
    assert c._is_node_online(now - seconds + 60, source=source) is True
    assert c._is_node_online(now - seconds - 60, source=source) is False


def test_strict_at_the_edge_on_both_judges(make):
    c = make()
    now = 1_800_000_000.0
    node = {"num": 0xCCCC0002, "user": {"id": "!cccc0002", "longName": "t"},
            "position": {"latitude": 19.4, "longitude": -155.2}}
    with patch("time.time", return_value=now):
        for age, online in ((WINDOW_S - 1, True), (WINDOW_S, False)):
            assert c._is_node_online(now - age, source="meshtastic") is online
            node["lastHeard"] = now - age
            f = c._parse_tcp_node("!cccc0002", node, now)
            assert f["properties"]["is_online"] is online


# --- persisted settings ------------------------------------------------------

def test_persisted_old_default_15_gives_way(make):
    c = make({"meshtastic_threshold_minutes": 15, "rns_threshold_minutes": 30, "region": "hi"})
    assert c.get_source_threshold_seconds("meshtastic") == WINDOW_S
    assert c.get_source_threshold_seconds("rns") == 1800
    assert c._settings.get("region") == "hi"


def test_a_value_the_operator_chose_stays(make):
    c = make({"meshtastic_threshold_minutes": 45, "rns_threshold_minutes": 15})
    assert c.get_source_threshold_seconds("meshtastic") == 45 * 60
    assert c.get_source_threshold_seconds("rns") == 15 * 60   # 15 is stale for Meshtastic only


def test_stale_default_is_dropped_on_load_and_loading_writes_nothing(tmp_path):
    p = tmp_path / "s.json"
    p.write_text('{"a": 15, "b": 15}')
    before = p.read_bytes()
    m = SettingsManager("s", defaults={"a": 120, "b": 1}, config_dir=tmp_path,
                        stale_defaults={"a": [15]})
    assert (m.get("a"), m.get("b")) == (120, 15)
    assert p.read_bytes() == before            # a reader never rewrites the operator's file
    m.save()
    assert json.loads(p.read_text())["a"] == 120


@pytest.mark.parametrize("bad", ["120", "abc", None, True, 0, -5, float("nan"), float("inf"), 1e30, [1]])
def test_an_unusable_setting_falls_back_and_never_breaks_the_collect(make, bad):
    c = make({"meshtastic_threshold_minutes": bad})
    assert c.get_source_threshold_seconds("meshtastic") == WINDOW_S
    c._collect_mqtt = lambda: [_feature(last_heard=time.time() - HALF_H, is_online=False)]
    assert _by_id(c._collect_locked())["!aaaa0001"]["is_online"] is True


# --- every path a Meshtastic node can take -----------------------------------

def _tracker(*nodes):
    """A REAL UnifiedNodeTracker: a mock invented an export the real one lacked
    (MeshForge review 11-08 F1)."""
    from gateway.node_models import UnifiedNode
    from gateway.node_tracker import UnifiedNodeTracker
    with patch.object(UnifiedNodeTracker, "_load_cache"):
        t = UnifiedNodeTracker()
    for num, age in nodes:
        mesh = {"num": num, "user": {"longName": f"n{num:x}"},
                "position": {"latitude": 19.43, "longitude": -155.2}}
        if age is not None:
            mesh["lastHeard"] = time.time() - age
        t.add_node(UnifiedNode.from_meshtastic(mesh))
    return t


@pytest.mark.parametrize("age,online", [(HALF_H, True), (THREE_H, False), (None, False)])
def test_path_gateway_tracker(make, age, online):
    c = make()
    del c._collect_unified_tracker
    with patch.object(mdc, "get_node_tracker", return_value=_tracker((0xAAAA0001, age))):
        got = _by_id(c._collect_locked())
    assert got["mesh_!aaaa0001"]["is_online"] is online


def _subscriber(age):
    from monitoring.mqtt_subscriber import MQTTNode, MQTTNodelessSubscriber
    s = MQTTNodelessSubscriber.__new__(MQTTNodelessSubscriber)
    n = MQTTNode(node_id="!bbbb0001", latitude=19.4, longitude=-155.2,
                 last_seen=datetime.now() - timedelta(seconds=age))
    n.last_heard = time.time() - age
    s.get_nodes_with_position = lambda: [n]
    s.is_connected = lambda: True
    return s


@pytest.mark.parametrize("age,online", [(HALF_H, True), (THREE_H, False)])
def test_path_mqtt_live(make, age, online):
    c = make()
    del c._collect_mqtt
    with patch.object(mdc, "get_local_subscriber", return_value=_subscriber(age)):
        got = _by_id(c._collect_locked())
    assert got["!bbbb0001"]["is_online"] is online


@pytest.mark.parametrize("age,online", [(HALF_H, True), (THREE_H, False)])
def test_path_mqtt_cache_file(make, age, online):
    c = make()
    del c._collect_mqtt
    (c._cache_dir / "mqtt_nodes.json").write_text(json.dumps(_subscriber(age).get_geojson()))
    with patch.object(mdc, "get_local_subscriber", side_effect=RuntimeError):
        got = _by_id(c._collect_locked())
    assert got["!bbbb0001"]["is_online"] is online


@pytest.mark.parametrize("age,online", [(HALF_H, True), (THREE_H, False), (None, False)])
def test_path_node_cache_file(make, tmp_path, age, online):
    c = make()
    del c._collect_node_tracker
    p = tmp_path / "home" / ".config" / "meshanchor" / "node_cache.json"
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps({"nodes": [n.to_dict() for n in _tracker((0xDDDD0002, age)).get_all_nodes()]}))
    with patch("utils.paths.MeshAnchorPaths.rns_nodes_cache_path", return_value=tmp_path / "none"):
        got = _by_id(c._collect_locked())
    assert got["mesh_!dddd0002"]["is_online"] is online


@pytest.mark.parametrize("stamp,online", [(HALF_H, True), (THREE_H, False), (None, False)])
def test_path_meshforge_maps_aggregate(make, stamp, online):
    # :8808 sends the heard epoch as `last_seen` and no `last_heard`
    c = make()
    c._collect_meshforge_maps = lambda: [_feature(
        "!eeee0001", is_online=not online,
        last_seen=None if stamp is None else time.time() - stamp)]
    assert _by_id(c._collect_locked())["!eeee0001"]["is_online"] is online


def _iface(age):
    i = MagicMock(myInfo=None, localNode=None)
    base = {"user": {"longName": "t"}, "lastHeard": time.time() - age}
    i.nodes = {"!cccc0003": {**base, "num": 0xCCCC0003,
                             "position": {"latitude": 19.4, "longitude": -155.2}},
               "!cccc0004": {**base, "num": 0xCCCC0004}}
    return i


@pytest.mark.parametrize("age,online", [(HALF_H, True), (THREE_H, False)])
def test_path_tcp_and_direct_radio_drain(make, age, online):
    feats, nopos, _ = make()._drain_interface_nodes(_iface(age), "meshtasticd")
    assert feats[0]["properties"]["is_online"] is online
    assert nopos[0]["is_online"] is online


def test_the_drain_uses_the_meshtastic_window_not_the_global(make):
    c = make({"online_status_threshold_minutes": 30, "meshtastic_threshold_minutes": 45})
    feats, _, _ = c._drain_interface_nodes(_iface(40 * 60), "meshtasticd")
    assert feats[0]["properties"]["is_online"] is True


@pytest.mark.parametrize("age,online", [(HALF_H, True), (THREE_H, False)])
def test_path_cli(make, age, online):
    line = json.dumps({"id": "!cccc0005", "lastHeard": time.time() - age, "user": {},
                       "position": {"latitude": 19.4, "longitude": -155.2}})
    assert make()._parse_meshtastic_info(line)[0]["properties"]["is_online"] is online


@pytest.mark.parametrize("age,online", [(HALF_H, True), (THREE_H, False)])
def test_path_http_with_and_without_a_position(make, age, online):
    c = make()
    del c._collect_meshtasticd
    c._collect_via_cli = c._collect_via_tcp_interface = lambda: []

    def node(nid, pos):
        return MagicMock(node_id=nid, long_name=nid, short_name="", has_position=pos,
                         latitude=19.4, longitude=-155.2, altitude=0, hw_model="", role="",
                         snr=None, via_mqtt=False, hops_away=1, last_heard=time.time() - age)
    client = MagicMock(is_available=True)
    client.get_nodes.return_value = [node("!cccc0006", True), node("!cccc0007", False)]
    with patch("utils._map_collector_meshtastic.get_http_client", return_value=client), \
         patch("utils._map_collector_meshtastic._HAS_MESHTASTIC_HTTP", True):
        geo = c._collect_locked()
    assert _by_id(geo)["!cccc0006"]["is_online"] is online
    # GPS-less nodes are the page's side list; this path never said online at all
    assert geo["properties"]["nodes_without_position"][0]["is_online"] is online


def test_a_source_saying_online_without_a_heard_time_is_overruled(make):
    c = make()
    for i, lh in enumerate((None, 0, "junk", time.time() + 10_000)):
        c._collect_mqtt = lambda lh=lh: [_feature(is_online=True, last_heard=lh, last_seen="2m ago")]
        assert _by_id(c._collect_locked())["!aaaa0001"]["is_online"] is False, lh


# --- the other networks' verdicts pass through untouched ----------------------

@pytest.mark.parametrize("network", ["rns", "meshcore", "aredn"])
@pytest.mark.parametrize("said", [True, False])
def test_other_networks_keep_their_sources_verdict(make, network, said):
    for path in ("_collect_unified_tracker", "_collect_meshcore", "_collect_aredn",
                 "_collect_rns_direct", "_collect_node_tracker", "_collect_meshforge_maps"):
        c = make()
        f = _feature("x1", network, is_online=said, last_heard=time.time() - HALF_H, last_seen="s")
        want = dict(f["properties"])
        setattr(c, path, lambda f=f: [f])
        got = _by_id(c._collect_locked())["x1"]
        got.pop("source_origin", None)
        assert got == want, path


def test_tracker_exports_a_heard_time_for_meshtastic_only():
    """The page's max_age_days filter drops a feature by last_heard and keeps one
    without it: exporting it for RNS/MeshCore would silently move those too."""
    from gateway.node_models import Position, UnifiedNode
    t = _tracker((0xAAAA0001, HALF_H))
    for net in ("rns", "meshcore"):
        n = UnifiedNode(id=net, network=net, name=net)
        n.position = Position(latitude=19.4, longitude=-155.2)
        n.last_seen = datetime.now()
        t.add_node(n)
    by = _by_id(t.to_geojson())
    assert by["mesh_!aaaa0001"]["last_heard"] == pytest.approx(time.time() - HALF_H, abs=5)
    assert "last_heard" not in by["rns"] and "last_heard" not in by["meshcore"]


# --- a stamp is not a hearing (review F1) --------------------------------------
# The tracker's last_seen also means "merged just now": a connect sweep of the
# radio's whole nodeDB stamps it on nodes nobody heard. Only `last_heard` counts.

NUM = 0xAAAA0001
MESH_ID = "mesh_!aaaa0001"


def _swept(last_heard=None, **extra):
    from gateway.node_models import UnifiedNode
    mesh = {"num": NUM, "user": {"longName": "n"},
            "position": {"latitude": 19.43, "longitude": -155.2}, **extra}
    if last_heard is not None:
        mesh["lastHeard"] = last_heard
    return UnifiedNode.from_meshtastic(mesh)


def _on_map(make, tracker):
    c = make()
    del c._collect_unified_tracker
    with patch.object(mdc, "get_node_tracker", return_value=tracker):
        return _by_id(c._collect_locked())[MESH_ID]


NOT_A_HEARING = [None, 0, -5, True, float("nan"), "ahead", "ms"]


def _stamp(kind):
    return {"ahead": time.time() + 3600, "ms": (time.time() - 60) * 1000}.get(kind, kind) \
        if isinstance(kind, str) else kind


@pytest.mark.parametrize("bad", ["ahead", "ms", None, 0])
@pytest.mark.parametrize("first_age", [None, 3 * 86400])
def test_a_resweep_without_a_valid_heard_time_is_not_a_hearing(make, first_age, bad):
    t = _tracker((NUM, first_age))
    for _ in range(2):                                   # every reconnect sweeps again
        t.add_node(_swept(_stamp(bad)))
    p = _on_map(make, t)
    assert p["is_online"] is False
    if first_age is None:
        assert not p.get("last_heard")
        assert p["last_seen"] == "unknown"               # not the sweep's "0s ago"
    else:
        assert p["last_heard"] == pytest.approx(time.time() - first_age, abs=5)
        assert p["last_seen"] == "3d ago"


def test_the_trackers_own_view_of_a_resweep_did_not_move():
    # control: what the tracker says about itself is the gateway's business
    t = _tracker((NUM, 3 * 86400))
    assert t.get_node(MESH_ID).is_online is False
    t.add_node(_swept())
    n = t.get_node(MESH_ID)
    assert n.is_online is True and (datetime.now() - n.last_seen).total_seconds() < 5


@pytest.mark.parametrize("ages,want", [((THREE_H, HALF_H), HALF_H),     # outside the tracker's 15 min
                                       ((HALF_H, THREE_H), HALF_H),     # never goes back
                                       ((THREE_H, 60), 60)])
def test_a_resweep_advances_the_heard_time_to_the_freshest(make, ages, want):
    t = _tracker((NUM, ages[0]))
    t.add_node(_swept(time.time() - ages[1]))
    p = _on_map(make, t)
    assert p["last_heard"] == pytest.approx(time.time() - want, abs=5)
    assert p["is_online"] is True


def test_a_held_time_the_clock_ran_ahead_of_yields_to_a_valid_one():
    # NTP stepped the clock back: max() alone would keep the forged stamp for good
    t = _tracker((NUM, HALF_H))
    t.get_node(MESH_ID).last_heard = time.time() + 86400
    assert "last_heard" not in _by_id(t.to_geojson())[MESH_ID]
    t.add_node(_swept(time.time() - 60))
    assert _by_id(t.to_geojson())[MESH_ID]["last_heard"] == pytest.approx(time.time() - 60, abs=5)


@pytest.mark.parametrize("kind", NOT_A_HEARING, ids=str)
def test_only_a_valid_lastheard_sets_it(kind):
    from gateway.node_models import valid_heard
    assert valid_heard(_stamp(kind)) is None


def _handler(cls_path, tracker):
    import importlib
    mod, cls = cls_path.rsplit(".", 1)
    h = getattr(importlib.import_module(mod), cls)
    h = h.__new__(h)
    h.node_tracker = tracker
    return h


def test_a_received_packet_is_a_hearing(make):
    t = _tracker((NUM, 3 * 86400))
    h = _handler("gateway.meshtastic_handler.MeshtasticHandler", t)
    h._on_receive({"from": NUM, "fromId": "!aaaa0001", "id": 1, "rxSnr": 5.0, "decoded": {"portnum": "X"}})
    p = _on_map(make, t)
    assert p["last_heard"] == pytest.approx(time.time(), abs=5)
    assert p["is_online"] is True


@pytest.mark.parametrize("method,payload", [("_update_node_from_mqtt", {}),
                                            ("_update_nodeinfo", {"longname": "L"})])
def test_a_received_mqtt_packet_is_a_hearing(method, payload):
    t = _tracker()
    h = _handler("gateway.mqtt_bridge_handler.MQTTBridgeHandler", t)
    getattr(h, method)({"from": NUM, "sender": "!bbbb0001", "payload": payload})
    assert t.get_node("!aaaa0001").last_heard == pytest.approx(time.time(), abs=5)


@pytest.mark.parametrize("method,decoded", [
    ("_handle_position", {"position": {"latitudeI": 194300000, "longitudeI": -1552000000}}),
    ("_handle_telemetry", {"telemetry": {"deviceMetrics": {"batteryLevel": 80}}}),
    ("_handle_telemetry", {"telemetry": {"environmentMetrics": {"temperature": 20.0}}}),
    ("_handle_telemetry", {"telemetry": {"airQualityMetrics": {"co2": 400}}})])
def test_a_packet_the_listener_received_is_a_hearing(method, decoded):
    from gateway.node_models import UnifiedNode
    from utils import message_listener as ml
    t = _tracker()
    t.add_node(UnifiedNode(id="!aaaa0001", network="meshtastic"))
    listener = ml.MessageListener.__new__(ml.MessageListener)
    with patch.object(ml, "get_node_tracker", return_value=t):
        getattr(listener, method)({}, decoded, "!aaaa0001")
    assert t.get_node("!aaaa0001").last_heard == pytest.approx(time.time(), abs=5)


def _node_cache(tmp_path):
    p = tmp_path / "home" / ".config" / "meshanchor" / "node_cache.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _save(tracker, path):
    with patch.object(type(tracker), "get_cache_file", return_value=path), \
         patch("utils.paths.MeshAnchorPaths.rns_nodes_cache_path", return_value=path.parent / "rns.json"):
        tracker._save_cache()


def _load(path):
    from gateway.node_tracker import UnifiedNodeTracker
    with patch.object(UnifiedNodeTracker, "get_cache_file", return_value=path):
        return UnifiedNodeTracker()


def test_the_heard_time_survives_save_and_load(make, tmp_path):
    path = _node_cache(tmp_path)
    t = _tracker((NUM, HALF_H))
    t.add_node(_swept())                                 # last_seen = now, heard 30 min ago
    _save(t, path)
    p = _on_map(make, _load(path))
    assert p["last_heard"] == pytest.approx(time.time() - HALF_H, abs=5)
    assert p["is_online"] is True


def _from_file(make, tmp_path):
    c = make()
    del c._collect_node_tracker
    with patch("utils.paths.MeshAnchorPaths.rns_nodes_cache_path", return_value=tmp_path / "none"):
        return _by_id(c._collect_locked())[MESH_ID]


def test_the_cache_file_carries_the_heard_time_not_the_stamp(make, tmp_path):
    path = _node_cache(tmp_path)
    t = _tracker((NUM, None))
    t.add_node(_swept())                                 # never heard, stamped now
    _save(t, path)
    p = _from_file(make, tmp_path)
    assert p["is_online"] is False and p["last_seen"] == "unknown"


def test_an_old_format_cache_file_means_not_known_to_be_heard(make, tmp_path):
    """No `last_heard` KEY = written before the field existed. Its last_seen may
    be a sweep's stamp and nothing in the file says which, so it is no evidence:
    offline until the gateway rewrites the file."""
    path = _node_cache(tmp_path)
    old = _tracker((NUM, 60)).get_node(MESH_ID).to_dict()
    old.pop("last_heard", None)
    path.write_text(json.dumps({"nodes": [old]}))
    assert _from_file(make, tmp_path)["is_online"] is False
    t = _load(path)
    assert _on_map(make, t)["is_online"] is False
    t.add_node(_swept(time.time() - HALF_H))             # the next sweep heals it
    assert _on_map(make, t)["is_online"] is True


def test_nothing_is_exported_for_a_both_node():
    from gateway.node_models import UnifiedNode
    t = _tracker((NUM, 60))
    t.add_node(UnifiedNode(id=MESH_ID, network="rns"))
    p = _by_id(t.to_geojson())[MESH_ID]
    assert p["network"] == "both" and "last_heard" not in p


# --- the MQTT subscriber: a mention or a guess is not a hearing (review R6) -------

FROM, UPLINK = 0x11112222, 0x33334444


def _sub(*known):
    """A real subscriber, no broker; `known` = node numbers last heard 3 h ago."""
    from monitoring.mqtt_subscriber import MQTTNode, MQTTNodelessSubscriber
    s = MQTTNodelessSubscriber()
    for num in known:
        nid = f"!{num:08x}"
        s._nodes[nid] = MQTTNode(node_id=nid, latitude=19.4, longitude=-155.2,
                                 last_seen=datetime.now() - timedelta(seconds=THREE_H))
        s._nodes[nid].last_heard = time.time() - THREE_H
    return s


def _msg(s, kind="position", payload=None, **over):
    data = {"from": FROM, "sender": f"!{UPLINK:08x}", "type": kind, "payload":
            {"latitude_i": 194300000, "longitude_i": -1552000000} if payload is None else payload, **over}
    s._handle_json_message("msh/US/2/json/LongFast/!33334444", json.dumps(data).encode())


def _heard_ages(s):
    return {nid: None if n.last_heard is None else round(time.time() - n.last_heard) for nid, n in s._nodes.items()}


def test_a_relay_guess_is_not_a_hearing(make):
    # the relay byte names 1 node in 256; the first known match may be another node
    guessed = 0xDEAD0077
    s = _sub(guessed)
    _msg(s, relay_node=0x77)
    n = s._nodes[f"!{guessed:08x}"]
    assert (datetime.now() - n.last_seen).total_seconds() < 5        # its own rule did not move
    s.is_connected = lambda: True
    c = make()
    del c._collect_mqtt
    with patch.object(mdc, "get_local_subscriber", return_value=s):
        by = _by_id(c._collect_locked())
    assert by[n.node_id]["is_online"] is False and by[n.node_id]["last_seen"] == "3h ago"
    assert by[f"!{FROM:08x}"]["is_online"] is True                   # the node it was FROM


def test_a_relay_placeholder_and_its_merge_are_not_a_hearing():
    s = _sub()
    for _ in range(2):                                               # minted, then stamped again
        _msg(s, relay_node=0x77)
    assert _heard_ages(s)["!????77"] is None
    s._ensure_node("!dead0077")                                      # full id learned by a mention
    ages = _heard_ages(s)
    assert "!????77" not in ages and ages["!dead0077"] is None
    s._discover_relay_node(0x88, {})
    s._ensure_node("!beef0099")
    s._nodes["!beef0088"] = s._nodes.pop("!beef0099")
    assert s._match_relay_to_full_node("!????88", "!beef0088") is True
    assert _heard_ages(s)["!beef0088"] is None


@pytest.mark.parametrize("known", [False, True])
def test_the_uplinker_and_a_node_a_payload_names_are_not_heard(known):
    third = 0x55556666
    s = _sub(UPLINK, third) if known else _sub()
    _msg(s, "nodeinfo", {"id": f"!{third:08x}", "longname": "x"})
    _msg(s, "neighborinfo", {"neighbors": [{"node_id": third}]})
    s._handle_encrypted_message("msh/US/2/e/LongFast/!33334444", b"")  # topic id = the uplinker
    ages = _heard_ages(s)
    want = THREE_H if known else None
    assert (ages[f"!{UPLINK:08x}"], ages[f"!{third:08x}"]) == (want, want)
    assert len(s._nodes) == 2                                        # and no node was minted for it


@pytest.mark.parametrize("kind,payload", [
    ("position", None), ("telemetry", {"device_metrics": {"battery_level": 80}}),
    ("nodeinfo", {"id": "!11112222", "longname": "n"}), ("text", {"text": "hi"}),
    ("neighborinfo", {}), ("", {})])
def test_any_message_from_a_known_node_is_a_hearing(kind, payload):
    s = _sub(FROM)
    _msg(s, kind, payload)
    assert _heard_ages(s)[f"!{FROM:08x}"] == 0


@pytest.mark.parametrize("bad", [None, 0, 0xFFFFFFFF, True, "junk", FROM + 2 ** 32])
def test_a_from_that_names_nobody_is_nobodys_hearing(bad):
    s = _sub(FROM, UPLINK)
    _msg(s, "", {}, **{"from": bad})
    assert set(_heard_ages(s).values()) == {THREE_H}
    t = _tracker()
    h = _handler("gateway.mqtt_bridge_handler.MQTTBridgeHandler", t)
    h._update_node_from_mqtt({"from": bad, "sender": f"!{UPLINK:08x}", "payload": {}})
    assert t.get_node(f"!{UPLINK:08x}").last_heard is None


def test_a_decrypted_text_is_a_hearing_of_its_sender():
    s = _sub()
    s._process_decrypted_text({"sender": FROM, "text": "hi"}, [])
    assert _heard_ages(s) == {f"!{FROM:08x}": 0}


def test_an_mqtt_file_without_the_heard_time_means_not_known_to_be_heard(make):
    s = _sub()
    s._ensure_node("!bbbb0001")
    s._nodes["!bbbb0001"].latitude, s._nodes["!bbbb0001"].longitude = 19.4, -155.2
    geo = s.get_geojson()
    assert "last_heard" not in geo["features"][0]["properties"]
    c = make()
    del c._collect_mqtt
    (c._cache_dir / "mqtt_nodes.json").write_text(json.dumps(geo))   # also the old file's shape
    with patch.object(mdc, "get_local_subscriber", side_effect=RuntimeError):
        assert _by_id(c._collect_locked())["!bbbb0001"]["is_online"] is False


def test_the_gateways_relay_guess_does_not_mark_the_guessed_node():
    # n43: MeshtasticHandler._discover_relay_node matches by the same last byte
    t = _tracker((0xDEAD0077, THREE_H))
    h = _handler("gateway.meshtastic_handler.MeshtasticHandler", t)
    h._network_topology = MagicMock()
    h._on_receive({"from": FROM, "id": 1, "relayNode": 0x77, "decoded": {"portnum": "X"}})
    assert h._network_topology.add_edge.call_args.kwargs["source_id"] == "mesh_!dead0077"
    assert t.get_node("mesh_!dead0077").last_heard == pytest.approx(time.time() - THREE_H, abs=5)
    h._on_receive({"from": FROM, "id": 2, "relayNode": 0x88, "decoded": {"portnum": "X"}})
    assert t.get_node("!????88").last_heard is None


# --- the freshest hearing wins, whichever source came first (review F2) ----------

def test_a_fresher_node_cache_beats_the_trackers_snapshot(make, tmp_path):
    # the map's tracker is a snapshot from map start; the gateway keeps writing the file
    path = _node_cache(tmp_path)
    _save(_tracker((NUM, THREE_H)), path)
    snap = _load(path)
    _save(_tracker((NUM, HALF_H)), path)
    c = make()
    del c._collect_unified_tracker, c._collect_node_tracker
    with patch.object(mdc, "get_node_tracker", return_value=snap), \
         patch("utils.paths.MeshAnchorPaths.rns_nodes_cache_path", return_value=tmp_path / "none"):
        p = _by_id(c._collect_locked())[MESH_ID]
    assert p["last_heard"] == pytest.approx(time.time() - HALF_H, abs=5)
    assert (p["is_online"], p["last_seen"], p["source"]) == (True, "30m ago", "unified_tracker")


MESH_PATHS = ["_collect_unified_tracker", "_collect_meshtasticd", "_collect_direct_radio",
              "_collect_mqtt", "_collect_node_tracker", "_collect_meshforge_maps"]


# direct USB runs only without meshtasticd: those two are never both live
@pytest.mark.parametrize("fresh,stale", [
    (a, b) for a in MESH_PATHS for b in MESH_PATHS
    if a != b and {a, b} != {"_collect_meshtasticd", "_collect_direct_radio"}])
def test_any_two_paths_merge_by_freshest_valid_heard_time(make, fresh, stale):
    now = time.time()
    for other in (now - THREE_H, 0, None, "junk", now + 9000, now * 1000):
        c = make()
        c._meshtasticd_present = lambda: False
        setattr(c, fresh, lambda: [_feature(last_heard=now - HALF_H, is_online=False)])
        setattr(c, stale, lambda other=other: [_feature(last_heard=other, is_online=True)])
        p = _by_id(c._collect_locked())["!aaaa0001"]
        assert (p["is_online"], p["last_heard"]) == (True, now - HALF_H), other


def test_a_string_heard_time_does_not_end_the_collect(make):
    c = make()
    c._collect_meshtasticd = lambda: [_feature(last_heard=time.time() - THREE_H)]
    c._collect_mqtt = lambda: [_feature(last_heard=str(time.time() - HALF_H))]
    assert _by_id(c._collect_locked())["!aaaa0001"]["is_online"] is True


def test_other_networks_still_keep_the_first_source(make):
    now = time.time()
    for net in ("rns", "meshcore", "aredn"):
        c = make()
        c._collect_unified_tracker = lambda net=net: [_feature("x", net, is_online=False, last_heard=now - THREE_H)]
        for later in ("_collect_node_tracker", "_collect_meshforge_maps"):
            setattr(c, later, lambda net=net: [_feature("x", net, is_online=True, last_heard=now)])
        p = _by_id(c._collect_locked())["x"]
        assert (p["is_online"], p["last_heard"]) == (False, now - THREE_H)


def test_heard_times_are_adopted_for_meshtastic_only(make, tmp_path):
    now = time.time()
    c = make()                                           # n36: :8808's epoch last_seen
    c._collect_meshforge_maps = lambda: [_feature("x", "rns", is_online=True, last_seen=now - 60)]
    p = _by_id(c._collect_locked())["x"]
    assert "last_heard" not in p and p["last_seen"] == now - 60
    c = make()                                           # n22: node_cache.json
    base = {"latitude": 19.4, "longitude": -155.2, "last_heard": now - 60}
    assert [c._node_cache_to_feature({"id": "x", "network": n, **base})["properties"]["last_heard"]
            for n in ("rns", "meshcore", "both", "meshtastic")] == [0, 0, 0, now - 60]


@pytest.mark.parametrize("held,other", [("meshtastic", "rns"), ("rns", "meshtastic")])
def test_a_heard_time_never_crosses_networks(make, held, other):
    now = time.time()                                    # n25b
    c = make()
    c._collect_unified_tracker = lambda: [_feature("x", held, last_heard=now - THREE_H)]
    c._collect_node_tracker = lambda: [_feature("x", other, last_heard=now - 60)]
    assert _by_id(c._collect_locked())["x"]["last_heard"] == now - THREE_H


@pytest.mark.parametrize("path", ["_collect_meshtasticd", "_collect_direct_radio"])
def test_the_radio_replaces_the_trackers_feature(make, path):
    now = time.time()                                    # n33: only the heard time is merged
    c = make()
    c._meshtasticd_present = lambda: False
    c._collect_unified_tracker = lambda: [_feature(source="tracker", snr=1, last_heard=now - 60)]
    setattr(c, path, lambda: [_feature(source="radio", snr=9, last_heard=now - HALF_H)])
    p = _by_id(c._collect_locked())["!aaaa0001"]
    assert (p["source"], p["snr"], p["last_heard"]) == ("radio", 9, now - 60)


def test_the_judged_time_is_left_as_an_epoch(make):
    # m05: the page's age text, the 30-day filter and the replay all read it
    c = make()
    heard = time.time() - HALF_H
    c._collect_meshforge_maps = lambda: [
        _feature("!00000001", last_seen=heard),
        _feature("!00000002", last_heard=datetime.fromtimestamp(heard).isoformat()),
        _feature("!00000003", last_heard=heard, last_seen=time.time() - THREE_H),   # m34
        _feature("!00000004", last_heard=time.time() - THREE_H, last_seen=heard)]
    by = _by_id(c._collect_locked())
    for nid in ("!00000001", "!00000002", "!00000003"):
        assert by[nid]["last_heard"] == pytest.approx(heard, abs=1), nid
        assert (by[nid]["is_online"], by[nid]["last_seen"]) == (True, "30m ago")
    assert by["!00000004"]["is_online"] is False         # last_heard wins over last_seen


def test_the_float_15_a_json_editor_writes_migrates_too(make):
    assert make({"meshtastic_threshold_minutes": 15.0}).get_source_threshold_seconds("meshtastic") == WINDOW_S


def test_a_bad_setting_is_said_once_per_value(make, caplog, monkeypatch):
    from utils import _map_collector_config as cfg
    monkeypatch.setattr(cfg, "_WARNED_BAD_THRESHOLD", set())
    c = make({"meshtastic_threshold_minutes": "2h"})
    for _ in range(5):
        c._collect_locked()
    c._settings.set("meshtastic_threshold_minutes", "3h")
    c._collect_locked()
    said = [r.getMessage() for r in caplog.records if "is not a number of minutes" in r.getMessage()]
    assert len(said) == 2 and "'2h'" in said[0] and "'3h'" in said[1]


# --- the last-known cache replay ---------------------------------------------

def _replay(c, *features, cache_age):
    held = {"type": "FeatureCollection", "features": list(features)}
    c._save_cache(held)
    with patch.object(lkc, "_monotonic", return_value=c._last_known._latest_mono + cache_age):
        return _by_id(c._collect_locked())


def test_replayed_meshtastic_node_is_judged_by_its_own_heard_time(make):
    now = time.time()
    by = _replay(make(),
                 _feature("!00000001", is_online=True, last_heard=now - 3600),
                 _feature("!00000002", is_online=True, last_heard=now - THREE_H),
                 cache_age=3600)
    assert by["!00000001"]["is_online"] is True
    assert by["!00000002"]["is_online"] is False
    assert {p["last_seen"] for p in by.values()} == {"cached"}   # never passes for live


def test_young_replay_still_ages_a_meshtastic_node_out(make):
    # judged online when saved, crossed 2 h since: the snapshot's verdict is stale
    by = _replay(make(), _feature(is_online=True, last_heard=time.time() - WINDOW_S - 60),
                 cache_age=300)
    assert by["!aaaa0001"]["is_online"] is False


def test_replay_keeps_todays_rule_for_everything_else(make):
    now = time.time()
    feats = [_feature("rns_1", "rns", is_online=True, last_heard=now - 60),
             _feature("mc_1", "meshcore", is_online=True, last_heard=now - 60),
             _feature("ar_1", "aredn", is_online=True, last_heard=now - 60),
             _feature("!00000003", is_online=True)]              # no heard time
    for cache_age, online in ((lkc.CACHE_ONLINE_AGE_S - 60, True), (lkc.CACHE_ONLINE_AGE_S + 60, False)):
        by = _replay(make(), *json.loads(json.dumps(feats)), cache_age=cache_age)
        assert {p["is_online"] for p in list(by.values())[:3]} == {online}
        assert ("last_seen" in by["rns_1"]) is (not online)
    assert by["!00000003"]["is_online"] is False


def test_an_old_replay_never_reads_online_from_a_last_seen_stamp(make):
    # m18: `last_seen` is about to be overwritten with "cached"; it is not the
    # entry's heard time in either order
    now = time.time()
    by = _replay(make(),
                 _feature("!00000001", is_online=True, last_seen=datetime.fromtimestamp(now - 600).isoformat()),
                 _feature("!00000002", is_online=True, last_seen=now - 600),
                 _feature("!00000003", is_online=False, last_seen="x", last_heard=now - 600),
                 cache_age=3600)
    assert [by[k]["is_online"] for k in sorted(by)] == [False, False, True]


def test_replay_from_disk_uses_the_configured_window(make):
    c = make({"meshtastic_threshold_minutes": 45})
    now = time.time()
    c._cache_file.write_text(json.dumps({"type": "FeatureCollection", "features": [
        _feature("!00000001", is_online=False, last_heard=now - 40 * 60),
        _feature("!00000002", is_online=True, last_heard=now - 50 * 60)]}))
    by = _by_id(c._collect_locked())
    assert (by["!00000001"]["is_online"], by["!00000002"]["is_online"]) == (True, False)


# --- the page names the window that judged ------------------------------------

HTML = (ROOT / "web" / "node_map.html").read_text(encoding="utf-8")


def _js(name):
    m = re.search(rf"\n    function {name}\(.*?\n    }}\n", HTML, re.S)
    assert m, f"function {name} not found"
    return " ".join(re.sub(r"(?m)^\s*//.*$", "", m.group(0)).split())


def test_geojson_names_the_meshtastic_window(make):
    c = make({"meshtastic_threshold_minutes": 45})
    assert c._collect_locked()["properties"]["meshtastic_online_window_minutes"] == 45


def test_page_text_names_the_window_for_meshtastic_only():
    win, txt = _js("meshtasticWindowText"), _js("nodeStatusText")
    assert "meshtastic_online_window_minutes" in win and "return null" in win
    assert "props.network === 'meshtastic' ? meshtasticWindowText() : null" in txt
    assert "if (!w) return props.is_online ? 'Online' : 'Offline';" in txt
    assert "props.last_seen === 'cached' ? ' (cached)' : ''" in txt
    assert "return (props.is_online ? 'Online · heard ≤ ' : 'Not heard in ') + w + cached;" in txt


def test_popup_and_card_use_the_one_status_reader():
    assert "${props.is_online ? '● ' : '○ '}${escHtml(nodeStatusText(props))}" in HTML
    assert "status.textContent = nodeStatusText(props);" in HTML
