"""MAP-H: a stopped daemon, broker, rnsd, meshtasticd or public list is named on the page.

Drilled live 2026-12-26: with meshanchor-daemon stopped, then mosquitto, the open
page said nothing. A box that never had the source must still say nothing.
"""
import importlib.util
import io
import json
import logging
import urllib.error
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from tests.test_map_h_honesty import _fn, _js
from utils.map_data_collector import MapDataCollector
from utils.meshforge_maps_lifecycle import UnitStatus

ABSENT = UnitStatus(installed=False, active=False, enabled=False)
RUNS = UnitStatus(installed=True, active=False, enabled=True)
OFF = UnitStatus(installed=True, active=False, enabled=False)
REFUSED = urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
RADIO = {"public_key": "ab" * 32, "radio_lat": 19.4, "radio_lon": -155.2,
         "source": "radio", "error": None, "last_refresh_ts": 1.0}
UNIT = "utils.meshforge_maps_lifecycle.get_unit_status"


@pytest.fixture
def c(tmp_path, monkeypatch):
    monkeypatch.setattr("utils.common.CONFIG_DIR", tmp_path)
    for mod in ("utils.paths", "gateway.meshcore_observer_status", "utils._map_collector_rns",
                "utils._map_local_source_gaps", "utils._map_collector_meshcore_public"):
        if importlib.util.find_spec(mod):
            monkeypatch.setattr(f"{mod}.get_real_user_home", lambda: tmp_path, raising=False)
    return MapDataCollector(cache_dir=tmp_path, enable_history=False)


def _units(**known):
    """systemd, as seen by the collector: every unit not named here is absent."""
    return patch(UNIT, side_effect=lambda unit="meshforge-maps", **k: known.get(unit.replace("-", "_"), ABSENT))


def _gaps(c, collect, **units):
    c._reset_source_gaps()
    c.__dict__.pop("_units_asked", None)    # each call is a box of its own; the 10 min reuse has its test
    with _units(**units):
        got = collect()
        return got, {g["source"]: g["reason"] for g in c._finish_source_gaps()}


def _http(body=None, error=None):
    if error is not None:
        return patch("urllib.request.urlopen", side_effect=error)
    cm = MagicMock()
    cm.__enter__.return_value = MagicMock(read=lambda *a: json.dumps(body).encode())
    cm.__exit__.return_value = False
    return patch("urllib.request.urlopen", return_value=cm)


def _doc(c, age_s=0, status="running", meshcore="healthy", **mqtt):
    """Write daemon_status.json as the daemon does. mqtt={} = no broker reader."""
    when = datetime.now(timezone.utc) - timedelta(seconds=age_s)
    services = {"gateway_bridge": {"running": True, "health": {"subsystems": {"meshcore": meshcore}}}}
    if mqtt:
        services["mqtt_subscriber"] = {"name": "mqtt_subscriber", "alive": True, "stats": mqtt.get("stats", mqtt)}
    path = c._cache_dir / ".config" / "meshanchor" / "daemon_status.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"daemon": {"status": status, "status_file_interval": 30},
                                "services": services, "updated_at": when.isoformat()}))
    return path


def _radio(c, body=None, error=None, **units):
    c._daemon_radio_state = None            # the 10 s reuse is not under test here
    with _http(body, error):
        return _gaps(c, c._collect_meshcore_self, **units)


# --- the daemon and its own radio -------------------------------------------

def test_a_stopped_daemon_is_a_gap(c):
    feature, gaps = _radio(c, error=REFUSED, meshanchor_daemon=RUNS)
    assert feature is None and list(gaps) == ["meshanchor_daemon"]
    assert "did not answer" in gaps["meshanchor_daemon"]


@pytest.mark.parametrize("unit", [ABSENT, OFF])
def test_no_daemon_here_or_one_turned_off_says_nothing(c, unit):
    _doc(c, age_s=9999, status="stopped", connected=True)      # left behind by an old install
    assert _radio(c, error=REFUSED, meshanchor_daemon=unit) == (None, {})
    assert _gaps(c, c._collect_mqtt, meshanchor_daemon=unit) == ([], {})


def test_a_daemon_with_no_unit_is_missed_once_its_radio_was_read(c):
    assert _radio(c, {"radio": RADIO})[1] == {}
    assert list(_radio(c, error=REFUSED)[1]) == ["meshanchor_daemon"]


def test_a_radio_that_answers_is_not_a_gap(c):
    feature, gaps = _radio(c, {"radio": RADIO}, meshanchor_daemon=RUNS)
    assert feature["properties"]["is_online"] is True and gaps == {}


def test_a_radio_without_coordinates_was_still_read(c):
    assert _radio(c, {"radio": {**RADIO, "radio_lat": None}}) == (None, {})


@pytest.mark.parametrize("radio,why", [
    ({**RADIO, "error": "Timeout reading radio state"}, "Timeout reading radio state"),
    ({"public_key": None, "source": None, "error": None}, "not been read yet"),
])
def test_a_radio_the_daemon_cannot_read_is_a_gap(c, radio, why):
    feature, gaps = _radio(c, {"radio": radio}, meshanchor_daemon=RUNS)
    assert list(gaps) == ["meshcore_radio"] and why in gaps["meshcore_radio"]
    assert feature is None or feature["properties"]["is_online"] is False


def test_an_unplugged_radio_is_a_gap_and_not_drawn_online(c):
    """/radio keeps serving the last values it read; the bridge knows better."""
    _doc(c, meshcore="disconnected")
    feature, gaps = _radio(c, {"radio": RADIO})
    assert "disconnected" in gaps["meshcore_radio"] and feature["properties"]["is_online"] is False
    _doc(c, meshcore="disconnected", age_s=600)       # old news is not news
    assert _radio(c, {"radio": RADIO})[1] == {}


def _503():
    return urllib.error.HTTPError("u", 503, "x", {}, io.BytesIO(b"{}"))


@pytest.mark.parametrize("meshcore,gap", [("disabled", False), ("disconnected", True), ("healthy", True)])
def test_a_daemon_with_no_radio_open(c, meshcore, gap):
    _doc(c, meshcore=meshcore)
    _, gaps = _radio(c, error=_503(), meshanchor_daemon=RUNS)
    assert ("meshcore_radio" in gaps) is gap and "meshanchor_daemon" not in gaps


def test_503_with_no_status_file_is_a_box_without_the_radio(c):
    assert _radio(c, error=_503(), meshanchor_daemon=RUNS)[1] == {}


@pytest.mark.parametrize("body", [[], {}, {"radio": None}, {"radio": "x"}])
def test_an_answer_that_is_not_a_radio_state_is_a_gap(c, body):
    assert "meshcore_radio" in _radio(c, body, meshanchor_daemon=RUNS)[1]


def test_http_500_is_a_gap(c):
    err = urllib.error.HTTPError("u", 500, "x", {}, io.BytesIO(b"{}"))
    assert "HTTP 500" in _radio(c, error=err, meshanchor_daemon=RUNS)[1]["meshcore_radio"]


@pytest.mark.parametrize("unit", [ABSENT, OFF])
def test_another_program_on_8081_is_not_our_daemon(c, unit):
    """HamClock's live port is 8081 too."""
    for kw in ({"body": {"x": 1}}, {"error": ValueError("not JSON")},
               {"error": urllib.error.HTTPError("u", 404, "x", {}, io.BytesIO(b""))}):
        assert _radio(c, meshanchor_daemon=unit, **kw) == (None, {})
    _doc(c, age_s=9999)                 # an old install's file, and a 503 from a stranger
    assert _radio(c, error=_503(), meshanchor_daemon=unit) == (None, {})


def test_an_old_read_error_does_not_outrank_a_bridge_that_is_connected(c):
    """/radio keeps `error` until its next refresh, which may never come."""
    stuck = {"radio": {**RADIO, "error": "Refresh failed"}}
    _doc(c, meshcore="healthy")
    feature, gaps = _radio(c, stuck)
    assert gaps == {} and feature["properties"]["is_online"] is True
    _doc(c, meshcore="degraded")                      # connected, with errors
    assert _radio(c, stuck)[1] == {}
    _doc(c, meshcore="healthy", age_s=600)            # an old "healthy" proves nothing
    assert "Refresh failed" in _radio(c, stuck)[1]["meshcore_radio"]
    _doc(c, meshcore="healthy")                       # never read: its marker IS missing
    assert "meshcore_radio" in _radio(c, {"radio": {"source": None, "error": "Timeout"}})[1]


def test_the_journal_says_the_daemon_is_back(c, caplog):
    with caplog.at_level(logging.WARNING, logger="utils._map_source_gaps"):
        _radio(c, error=REFUSED, meshanchor_daemon=RUNS)
        _radio(c, {"radio": RADIO}, meshanchor_daemon=RUNS)
        assert "meshanchor_daemon is read again" in caplog.text
        caplog.clear()
        _radio(c, error=REFUSED, meshanchor_daemon=RUNS)
        _radio(c, error=_503(), meshanchor_daemon=RUNS)      # back, though with no radio
    assert "meshanchor_daemon is read again" in caplog.text


def test_the_reused_answer_is_no_gap(c):
    _radio(c, {"radio": RADIO})
    with _http(error=REFUSED):                 # inside the 10 s reuse
        assert _gaps(c, c._collect_meshcore_self)[1] == {}


# --- MQTT --------------------------------------------------------------------

def test_the_broker_going_away_is_a_gap_and_coming_back_is_not(c, caplog):
    _doc(c, connected=True)
    assert _gaps(c, c._collect_mqtt) == ([], {})
    with caplog.at_level(logging.WARNING, logger="utils._map_source_gaps"):
        _doc(c, connected=False)
        assert "not connected" in _gaps(c, c._collect_mqtt)[1]["mqtt"]
        _doc(c, connected=True)
        assert _gaps(c, c._collect_mqtt)[1] == {}
    assert "mqtt is read again" in caplog.text


def test_no_broker_reader_on_this_box_says_nothing(c):
    assert _gaps(c, c._collect_mqtt, meshanchor_daemon=RUNS) == ([], {})     # no status file
    _doc(c)
    assert _gaps(c, c._collect_mqtt, meshanchor_daemon=RUNS) == ([], {})     # file, no reader


@pytest.mark.parametrize("kw", [{"age_s": 600}, {"status": "stopped"}, {"age_s": -600}])
def test_a_reader_whose_daemon_is_gone_is_a_gap(c, kw):
    _doc(c, connected=True, **kw)
    assert "mqtt" in _gaps(c, c._collect_mqtt, meshanchor_daemon=RUNS)[1]


@pytest.mark.parametrize("stats", [{"node_count": 0}, {"connected": "yes"}, "junk", None])
def test_a_daemon_that_does_not_say_is_unknown_not_fine(c, stats):
    _doc(c, stats=stats)
    assert "restart" in _gaps(c, c._collect_mqtt)[1]["mqtt"]


def test_an_unreadable_status_file(c):
    _doc(c).write_text("{half")
    assert _gaps(c, c._collect_mqtt) == ([], {})
    assert "mqtt" in _gaps(c, c._collect_mqtt, meshanchor_daemon=RUNS)[1]


def test_nodes_already_read_are_served_with_the_gap(c):
    _doc(c, connected=False)
    (c._cache_dir / "mqtt_nodes.json").write_text(
        json.dumps({"type": "FeatureCollection", "features": [{"properties": {"id": "x"}}]}))
    feats, gaps = _gaps(c, c._collect_mqtt)
    assert len(feats) == 1 and "mqtt" in gaps
    (c._cache_dir / "mqtt_nodes.json").write_text("{half")
    _doc(c, connected=True)
    assert "could not be read" in _gaps(c, c._collect_mqtt)[1]["mqtt_nodes"]


def test_a_node_file_that_reads_again_is_said_to_be_read_again(c, caplog):
    path = c._cache_dir / "mqtt_nodes.json"
    path.write_text("{half")
    with caplog.at_level(logging.WARNING, logger="utils._map_source_gaps"):
        assert "mqtt_nodes" in _gaps(c, c._collect_mqtt)[1]
        path.write_text(json.dumps({"type": "FeatureCollection", "features": []}))
        assert _gaps(c, c._collect_mqtt)[1] == {}
        assert "mqtt_nodes is read again" in caplog.text
        caplog.clear()
        _doc(c, connected=False)
        assert list(_gaps(c, c._collect_mqtt)[1]) == ["mqtt"]
        _doc(c)                         # reader turned off: the broker never came back
        assert _gaps(c, c._collect_mqtt)[1] == {}
    assert "mqtt is no longer expected" in caplog.text and "read again" not in caplog.text


def test_the_daemon_really_exports_connected():
    """Both halves of the hop: the key the map reads is the one the daemon writes."""
    from daemon import MQTTSubscriberService
    from monitoring.mqtt_subscriber import MQTTNodelessSubscriber
    svc = MQTTSubscriberService()
    svc._subscriber = MQTTNodelessSubscriber(config={"broker": "localhost"})
    assert svc.get_status()["stats"]["connected"] is False
    svc._subscriber._connected = True
    assert svc.get_status()["stats"]["connected"] is True


# --- RNS ---------------------------------------------------------------------

SHARED = "utils.service_check.check_rns_shared_instance"


def test_a_stopped_rnsd_is_a_gap_only_where_it_belongs(c):
    with patch(SHARED, return_value=False):
        assert "not running" in _gaps(c, c._collect_rns_direct, rnsd=RUNS)[1]["rns"]
        assert _gaps(c, c._collect_rns_direct, rnsd=OFF) == ([], {})
        assert _gaps(c, c._collect_rns_direct) == ([], {})
        wants = c._cache_dir / ".config/systemd/user/default.target.wants"
        wants.mkdir(parents=True)
        (wants / "rnsd.service").write_text("")            # rnsd as the user's own service
        assert "rns" in _gaps(c, c._collect_rns_direct)[1]


def test_rnsd_running_but_not_readable_is_a_gap(c):
    mod = "utils._map_collector_rns"
    with patch(SHARED, return_value=True), patch(f"{mod}._HAS_RNS", False):
        assert "library" in _gaps(c, c._collect_rns_direct)[1]["rns"]
    with patch(SHARED, return_value=True), patch(f"{mod}._HAS_RNS", True), \
            patch(f"{mod}._RNS", MagicMock()) as rns, patch(f"{mod}._rns_is_initialized", return_value=False), \
            patch("utils.paths.ReticulumPaths.get_configured_instance_name", return_value="t"):
        rns.Transport.path_table = {}
        with patch("utils.rns_init.open_reticulum", return_value=None):
            assert "rns" in _gaps(c, c._collect_rns_direct)[1]
        with patch("utils.rns_init.open_reticulum", side_effect=RuntimeError("x")):
            assert "RuntimeError" in _gaps(c, c._collect_rns_direct)[1]["rns"]
        with patch("utils.rns_init.open_reticulum", return_value=object()):
            assert _gaps(c, c._collect_rns_direct) == ([], {})
    with patch(SHARED, return_value=False):                # it was read before
        assert "rns" in _gaps(c, c._collect_rns_direct)[1]


@pytest.mark.parametrize("error,joined,read", [
    ("signal only works in main thread of the main interpreter", True, True),
    ("signal only works in main thread of the main interpreter", False, False),
    ("bad config", False, False),
])
def test_a_half_started_rns_is_never_called_read(c, error, joined, read):
    """RNS keeps its instance from the first line of its constructor, joins,
    then installs signal handlers. Off the main thread only that last step
    fails (seen live 2026-12-26); any earlier failure must stay a gap."""
    mod = "utils._map_collector_rns"
    inst = MagicMock(is_connected_to_shared_instance=joined, is_shared_instance=False,
                     is_standalone_instance=False)
    with patch(SHARED, return_value=True), patch(f"{mod}._HAS_RNS", True), \
            patch(f"{mod}._RNS", MagicMock()) as rns, \
            patch("utils.paths.ReticulumPaths.get_configured_instance_name", return_value="t"), \
            patch("utils.rns_init.open_reticulum", side_effect=ValueError(error)):
        rns.Transport.path_table = {}
        rns.Reticulum.get_instance.side_effect = [None] + [inst] * 9
        for _ in range(2):          # the second collect finds the instance already there
            assert ("rns" in _gaps(c, c._collect_rns_direct, rnsd=RUNS)[1]) is not read


# --- public MeshCore directory ------------------------------------------------

def _public(c, **http):
    pytest.importorskip("msgpack")
    with _http(**http):
        return _gaps(c, c._collect_meshcore_public)


def _public_cache(c, age_h, raw=None):
    import os
    import time
    msgpack = pytest.importorskip("msgpack")
    p = c._meshcore_public_cache_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(msgpack.packb([{"pk": "ab", "lat": 1.5, "lon": 2.5}]) if raw is None else raw)
    os.utime(p, (time.time() - age_h * 3600,) * 2)


def test_offline_box_that_never_had_the_list_says_nothing(c):
    assert _public(c, error=REFUSED) == ([], {})


def test_a_short_outage_with_a_recent_list_says_nothing_a_long_one_does(c):
    _public_cache(c, 5)
    feats, gaps = _public(c, error=REFUSED)
    assert len(feats) == 1 and gaps == {}
    _public_cache(c, 50)
    feats, gaps = _public(c, error=REFUSED)
    assert len(feats) == 1 and "50 h old" in gaps["meshcore_public"]


def test_a_chosen_list_address_is_missed_with_no_saved_copy(c):
    c._settings.set("meshcore_public_url", "http://10.9.9.9/list")
    assert "meshcore_public" in _public(c, error=REFUSED)[1]


def test_a_list_that_does_not_decode_is_a_gap(c):
    _public_cache(c, 0, raw=b"\xc1")
    assert "meshcore_public" in _public(c, error=REFUSED)[1]
    _public_cache(c, 0, raw=b"\x01")
    assert "meshcore_public" in _public(c, error=REFUSED)[1]


def test_turned_off_says_nothing(c):
    _public_cache(c, 50)
    c._settings.set("meshcore_public_enabled", False)
    assert _public(c, error=REFUSED) == ([], {})


# --- meshtasticd ---------------------------------------------------------------

def _mtd(c, port_open, tcp=None, wedged=False, error=None, cli=None, http=(), **units):
    def via_tcp():
        c._meshtasticd_collect_wedged = wedged
        c._meshtasticd_error = error
        return tcp or []
    with patch.object(c, "_collect_via_http", return_value=list(http)), \
            patch.object(c, "_collect_via_tcp_interface", side_effect=via_tcp), \
            patch.object(c, "_collect_via_cli", return_value=cli or []), \
            patch("utils._map_collector_meshtastic.socket.socket") as s:
        s.return_value.connect_ex.return_value = 0 if port_open else 111
        return _gaps(c, c._collect_meshtasticd, **units)[1]


def test_meshtasticd(c):
    assert "did not answer" in _mtd(c, False, meshtasticd=RUNS)["meshtasticd"]
    assert _mtd(c, False) == {} and _mtd(c, False, meshtasticd=OFF) == {}
    assert "node list" in _mtd(c, True, wedged=True)["meshtasticd"]
    assert "OSError" in _mtd(c, True, error="OSError")["meshtasticd"]
    assert _mtd(c, True, error="OSError", cli=[{}]) == {}          # another way in worked
    assert _mtd(c, True) == {}                                     # answered, nothing placed
    assert "meshtasticd" in _mtd(c, False)                         # and was read before


def test_meshtasticd_on_another_host_is_missed_with_no_unit_here(c):
    c._settings.set("meshtasticd_host", "radio.lan")
    assert "radio.lan" in _mtd(c, False)["meshtasticd"]


def test_a_failed_interface_read_is_reported(c):
    mgr = MagicMock()
    mgr.acquire_lock.return_value = True
    mgr._create_interface.side_effect = OSError("gone")
    c._collect_interface_bounded(mgr, "meshtasticd", 5)
    assert c._meshtasticd_error == "OSError"
    mgr._create_interface.side_effect = None
    mgr._create_interface.return_value = MagicMock(nodes={})
    c._collect_interface_bounded(mgr, "meshtasticd", 5)
    assert c._meshtasticd_error is None


# --- systemd is asked rarely; the page has words --------------------------------

def test_systemd_is_asked_once_while_a_source_stays_down(c):
    with patch(UNIT, return_value=RUNS) as ask, _http(error=REFUSED):
        for _ in range(3):
            c._reset_source_gaps()
            c._collect_meshcore_self()
    assert ask.call_count == 1


def test_page_names_every_source(tmp_path):
    names = ["meshanchor_daemon", "meshcore_radio", "mqtt", "mqtt_nodes", "rns", "meshcore_public", "meshtasticd"]
    got = _js(_fn("sourceGapText"), json.dumps([[{"source": n, "reason": "r"}] for n in names])
              + ".map(sourceGapText)", tmp_path)
    assert not [n for n, text in zip(names, got) if "missing: " + n in text]
