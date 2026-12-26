"""MAP-H: a map source that could not be read is named on the page.

Before, a stopped shared map (meshforge-maps) and an AREDN node that did not
answer each looked the same as one with nothing to show.
"""
import html
import json
import logging
import re
import shutil
import subprocess
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from utils.aredn import AREDNLink, AREDNNode, LinkType
from utils.map_data_collector import MapDataCollector
from utils.meshforge_maps_lifecycle import UnitStatus

PAGE = (Path(__file__).resolve().parents[1] / "web/node_map.html").read_text(encoding="utf-8")
URLOPEN = "utils.meshforge_maps_client.urllib.request.urlopen"
UNIT = "utils.meshforge_maps_lifecycle.get_unit_status"
ABSENT = UnitStatus(installed=False, active=False, enabled=False)
RUNS = UnitStatus(installed=True, active=False, enabled=True)      # enabled, not up
OFF = UnitStatus(installed=True, active=False, enabled=False)      # turned off on purpose
EMPTY = {"type": "FeatureCollection", "features": []}
REFUSED = urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))


@pytest.fixture
def c(tmp_path, monkeypatch):
    monkeypatch.setattr("utils.common.CONFIG_DIR", tmp_path)
    return MapDataCollector(cache_dir=tmp_path, enable_history=False)


def _reply(body):
    cm = MagicMock()
    cm.__enter__.return_value = MagicMock(status=200, read=lambda: json.dumps(body).encode())
    cm.__exit__.return_value = False
    return cm


def _pull(c, unit=RUNS, **urlopen):
    """One collect's worth of the shared map; returns (features, gaps)."""
    c._reset_source_gaps()
    with patch(URLOPEN, **urlopen), patch(UNIT, return_value=unit):
        return c._collect_meshforge_maps(), c._finish_source_gaps()


# --- shared map ------------------------------------------------------------

@pytest.mark.parametrize("urlopen,why", [
    ({"side_effect": REFUSED}, "connection refused"),
    ({"side_effect": urllib.error.URLError(TimeoutError("timed out"))}, "timed out"),
    ({"side_effect": urllib.error.HTTPError("u", 503, "x", {}, None)}, "HTTP 503"),
    ({"return_value": _reply({"features": "no"})}, "not a node list"),
    ({"return_value": _reply(None)}, "not a node list"),
])
def test_an_installed_shared_map_that_fails_is_a_gap(c, urlopen, why):
    features, gaps = _pull(c, **urlopen)
    assert features == []
    (gap,) = gaps
    assert gap["source"] == "meshforge_maps" and why in gap["reason"] and ":8808" in gap["reason"]


def test_a_shared_map_that_answers_with_nothing_is_not_a_gap(c):
    assert _pull(c, return_value=_reply({"type": "FeatureCollection", "features": []})) == ([], [])


def test_a_box_that_never_had_one_says_nothing_and_asks_systemd_once(c):
    with patch(URLOPEN, side_effect=REFUSED), patch(UNIT, return_value=ABSENT) as ask:
        for _ in range(3):
            c._reset_source_gaps()
            assert c._collect_meshforge_maps() == [] and c._finish_source_gaps() == []
    assert ask.call_count == 1


@pytest.mark.parametrize("answered", [False, True])
def test_one_turned_off_on_purpose_is_not_missed(c, answered):
    """disabled + stopped is an operator's decision (docs/fleet_roles.yaml has such boxes)."""
    if answered:
        _pull(c, return_value=_reply(EMPTY))
    assert _pull(c, unit=OFF, side_effect=REFUSED)[1] == []


def test_a_remote_endpoint_is_missed_with_no_unit_here(c):
    from utils.meshforge_maps_config import MapsConfig
    with patch("utils.meshforge_maps_config.load_maps_config", return_value=MapsConfig("maps.lan", 8808, 1.0)):
        _, gaps = _pull(c, unit=ABSENT, side_effect=REFUSED)
    assert "maps.lan:8808" in gaps[0]["reason"]


@pytest.mark.parametrize("unit", [ABSENT, UnitStatus(False, None, None, error="no systemctl")])
def test_a_saved_local_endpoint_is_missed_with_no_unit(c, unit):
    from utils.meshforge_maps_config import save_maps_config
    assert _pull(c, unit=unit, side_effect=REFUSED)[1] == []
    save_maps_config(host="localhost", port=9000)
    assert "localhost:9000" in _pull(c, unit=unit, side_effect=REFUSED)[1][0]["reason"]


def test_a_restarting_shared_map_has_not_recovered(c, caplog):
    """It answers 200 with no nodes until its first collect ends."""
    _pull(c, side_effect=REFUSED)
    with caplog.at_level(logging.WARNING, logger="utils._map_source_gaps"):
        _, gaps = _pull(c, return_value=_reply({**EMPTY, "properties": {"collecting": True}}))
    assert "just started" in gaps[0]["reason"] and "read again" not in caplog.text


PT = {"type": "Point", "coordinates": [-157.8, 21.3]}


def test_malformed_rows_are_dropped_and_counted(c):
    rows = [{"geometry": PT, "properties": p} for p in ("x", None, {"id": [1]}, {}, {"id": "ok"})]
    rows += [{"geometry": g, "properties": {"id": "g"}} for g in (
        None, "x", {}, {"coordinates": "xy"}, {"coordinates": [None, 5]}, {"coordinates": [1]})] + [7]
    feats, gaps = _pull(c, return_value=_reply({"type": "FeatureCollection", "features": rows}))
    assert [f["properties"]["id"] for f in feats] == ["ok"]
    assert gaps == [{"source": "meshforge_maps", "reason": "11 of 12 nodes could not be read"}]


def test_turning_it_off_is_not_reported_as_a_recovery(c, caplog):
    clock = [1000.0]
    with patch("utils._map_local_source_gaps.time.monotonic", lambda: clock[0]), \
            caplog.at_level(logging.WARNING, logger="utils._map_source_gaps"):
        assert _pull(c, side_effect=REFUSED)[1]
        clock[0] += 599
        assert _pull(c, unit=OFF, side_effect=REFUSED)[1]          # not asked again yet
        clock[0] += 2
        assert _pull(c, unit=OFF, side_effect=REFUSED)[1] == []
    assert "no longer expected" in caplog.text and "read again" not in caplog.text


def test_an_answer_makes_the_next_failure_ask_systemd_afresh(c):
    _pull(c, side_effect=REFUSED)
    _pull(c, return_value=_reply(EMPTY))
    assert _pull(c, unit=OFF, side_effect=REFUSED)[1] == []


def test_disabled_but_running_is_still_missed(c):
    by_hand = UnitStatus(installed=True, active=True, enabled=False)
    assert _pull(c, unit=by_hand, side_effect=REFUSED)[1]


def test_one_that_answered_before_is_missed_when_it_stops(c):
    _pull(c, unit=ABSENT, return_value=_reply({"type": "FeatureCollection", "features": []}))
    assert _pull(c, unit=ABSENT, side_effect=REFUSED)[1]


def test_the_journal_says_it_once_and_says_when_it_is_back(c, caplog):
    with caplog.at_level(logging.WARNING, logger="utils._map_source_gaps"):
        for _ in range(3):
            _pull(c, side_effect=REFUSED)
        assert len(caplog.records) == 1
        _pull(c, return_value=_reply({"type": "FeatureCollection", "features": []}))
        assert len(caplog.records) == 2 and "read again" in caplog.text


# --- AREDN -----------------------------------------------------------------

def _aredn(c, replies):
    """replies: ip -> AREDNNode, or an error word for a node that cannot be read."""
    def client(ip, timeout=None):
        r = replies[ip]
        return MagicMock(get_node_info=lambda: None if isinstance(r, str) else r,
                         last_error=r if isinstance(r, str) else None)
    c._reset_source_gaps()
    with patch.object(MapDataCollector, "_get_aredn_node_ip", return_value="hap"), \
            patch("utils.map_data_collector.AREDNClient", side_effect=client):
        return c._collect_aredn(), {g["source"]: g["reason"] for g in c._finish_source_gaps()}


def _node(name, *links, **kw):
    return AREDNNode(hostname=name, latitude=21.3, longitude=-157.8, links=list(links), **kw)


def _link(ip, **kw):
    return AREDNLink(ip=ip, hostname=ip, link_type=LinkType.RF, **kw)


def test_no_links_and_not_reported_are_different(c):
    feats, gaps = _aredn(c, {"hap": _node("A")})
    assert len(feats) == 1 and gaps == {}
    feats, gaps = _aredn(c, {"hap": _node("A", links_reported=False)})
    assert len(feats) == 1 and gaps == {"aredn": "link table not reported"}


def test_a_node_that_does_not_answer_is_a_gap(c):
    assert _aredn(c, {"hap": "timeout"}) == ([], {"aredn": "node hap could not be read (timeout)"})


def test_neighbors_that_do_not_answer_are_counted(c):
    feats, gaps = _aredn(c, {"hap": _node("A", _link("n1", signal=-80, noise=-80), _link("n2")),
                             "n1": _node("B"), "n2": "timeout"})
    assert gaps == {"aredn": "1 of 2 neighbors did not answer"}
    assert feats[1]["properties"]["snr"] == 0        # a measured 0 dB, not "none"
    assert feats[1]["properties"]["link_quality"] is None


def _aredn_nobody_answers(c):
    """The real finder, every connect refused: the path a dead node takes."""
    c._reset_source_gaps()
    with patch("socket.socket") as sock:
        sock.return_value.connect_ex.return_value = 111
        return c._collect_aredn(), {g["source"]: g["reason"] for g in c._finish_source_gaps()}


def test_no_aredn_node_here_is_not_a_gap(c):
    assert _aredn_nobody_answers(c) == ([], {})


@pytest.mark.parametrize("ips", [["10.9.9.9"], "10.9.9.9"])
def test_a_configured_node_that_is_down_is_a_gap(c, ips):
    c._settings.set("aredn_node_ips", ips)
    assert _aredn_nobody_answers(c) == ([], {"aredn": "node 10.9.9.9 did not answer"})


def test_a_found_node_that_goes_down_is_a_gap(c):
    _aredn(c, {"hap": _node("A")})
    assert _aredn_nobody_answers(c) == ([], {"aredn": "node hap did not answer"})


def test_a_node_taken_out_of_the_settings_was_not_read_again(c, caplog):
    c._settings.set("aredn_node_ips", ["10.9.9.9"])
    with caplog.at_level(logging.WARNING, logger="utils._map_source_gaps"):
        _aredn_nobody_answers(c)
        c._settings.set("aredn_node_ips", [])
        assert _aredn_nobody_answers(c) == ([], {})
        assert "no longer expected" in caplog.text and "read again" not in caplog.text
        c._settings.set("aredn_node_ips", ["10.9.9.9"])
        _aredn_nobody_answers(c)
        _aredn(c, {"hap": _node("A")})
        assert "read again" in caplog.text


def test_a_failing_neighbor_read_and_a_failing_collect_are_gaps(c):
    c._reset_source_gaps()
    with patch.object(MapDataCollector, "_get_aredn_node_ip", return_value="hap"), \
            patch("utils.map_data_collector.AREDNClient", side_effect=[
                MagicMock(get_node_info=lambda: _node("A", _link("n1"))), RuntimeError("x"), RuntimeError("y")]):
        assert len(c._collect_aredn()) == 1
        assert "1 of 1 neighbors" in c._finish_source_gaps()[0]["reason"]
        c._collect_aredn()
        assert "RuntimeError" in c._finish_source_gaps()[0]["reason"]


def test_tui_neighbor_count_is_unknown_when_the_table_is(capsys):
    from handlers import aredn as h_aredn
    h = h_aredn.AREDNHandler()
    h.set_context(MagicMock())
    src = Path(h_aredn.__file__).read_text(encoding="utf-8")
    assert "if node.links_complete:" in src and "Neighbors:  UNKNOWN ({node.links_gap})" in src


# --- to the page -----------------------------------------------------------

def test_the_gap_reaches_the_served_document_and_leaves_it(c):
    others = [n for n in dir(MapDataCollector) if n.startswith("_collect_")
              and n not in ("_collect_locked", "_collect_meshforge_maps", "_collect_meshcore_self")]
    ps = [patch.object(MapDataCollector, n, return_value=[]) for n in others]
    ps += [patch.object(MapDataCollector, "_collect_meshcore_self", return_value=None),
           patch(URLOPEN, side_effect=[REFUSED, _reply(EMPTY)]), patch(UNIT, return_value=RUNS)]
    for p in ps:
        p.start()
    try:
        doc = c.collect()
        gaps = [g["source"] for g in doc["properties"]["source_gaps"]]
        with c._collect_lock:
            after = c._collect_locked()["properties"]["source_gaps"]
    finally:
        for p in ps:
            p.stop()
    assert gaps == ["meshforge_maps"]
    assert after == []          # a real collect clears it, not only a test helper


def _js(funcs, expr, tmp_path):
    """Run page functions in node or headless chromium; skip when there is neither."""
    node = shutil.which("node")
    if node:
        f = tmp_path / "t.js"
        f.write_text(funcs + "\nprocess.stdout.write(JSON.stringify(" + expr + "));")
        return json.loads(subprocess.run([node, str(f)], capture_output=True, text=True, timeout=20, check=True).stdout)
    chromium = shutil.which("chromium") or shutil.which("chromium-browser")
    if not chromium:
        pytest.skip("no node and no chromium: page JS not executed")
    f = tmp_path / "t.html"
    f.write_text("<pre id=o></pre><script>" + funcs + "\ndocument.getElementById('o').textContent=JSON.stringify("
                 + expr + ")</script>")
    for n in range(2):   # headless chromium sometimes hangs on a busy box
        try:
            out = subprocess.run([chromium, "--headless", "--disable-gpu", "--no-sandbox", f"--user-data-dir={tmp_path}/p{n}",
                                  "--dump-dom", f.as_uri()], capture_output=True, text=True, timeout=12).stdout
        except subprocess.TimeoutExpired:
            continue
        m = re.search(r'<pre id="o">(.*?)</pre>', out, re.S)
        if m and m.group(1):
            return json.loads(html.unescape(m.group(1)))
    pytest.fail("chromium gave no result twice")


def _fn(name):
    m = re.search(rf"(?ms)^( *)function {name}\(.*?^\1}}$", PAGE)
    assert m, name
    return m.group(0)


def test_page_words(tmp_path):
    got = _js(_fn("sourceGapText"), "[[{source:'meshforge_maps',reason:'timed out at x'},{source:'aredn',reason:'r'}],"
              "[],undefined,'junk',[null,{source:'z'}]].map(sourceGapText)", tmp_path)
    assert got == ["Some nodes may be missing: the shared map (timed out at x); AREDN (r)", "", "", "",
                   "Some nodes may be missing: z (reason unknown)"]


def test_page_shows_it_as_text_and_clears_it(tmp_path):
    fake = """
      const made = {}; const document = {body: {appendChild: e => { made[e.id] = e; }},
        createElement: () => ({setAttribute() {}, remove() { delete made[this.id]; }}),
        getElementById: id => made[id] || null};
      function run() {
        showSourceGaps([{source: 'aredn', reason: '<img>'}]);
        const shown = made['map-gap-notice'].textContent;
        showSourceGaps([]);
        return [shown, Object.keys(made).length];
      }"""
    assert "innerHTML" not in _fn("showSourceGaps")
    script = "function wrap(){" + _fn("sourceGapText") + _fn("showSourceGaps") + fake + "return run();}"
    assert _js(script, "wrap()", tmp_path) == ["Some nodes may be missing: AREDN (<img>)", 0]


def test_every_load_updates_the_notice():
    assert "showSourceGaps(props.source_gaps);" in _fn("loadNodes")


def test_page_battery_words(tmp_path):
    got = _js(_fn("batteryText"), "[101,100,0,22,-1,null,'<b>'].map(batteryText)", tmp_path)
    assert got == ["Powered or full", "100%", "0%", "22%", "0%", "--", "--"]
    assert "<span>${batteryText(props.battery)}</span>" in PAGE
    assert "getElementById('card-battery').textContent = batteryText(props.battery);" in PAGE
    assert PAGE.count("showSourceGaps(") == 2         # its definition and loadNodes
    assert "battery}%<" not in PAGE and "battery + '%'" not in PAGE and "battery}%`" not in PAGE
