"""Maps audit H1: a failed node fetch must say the map is blind, never draw
built-in demo nodes. The old fallback drew an online "Honolulu Gateway" and the
marker diff then removed the real nodes. (MeshForge has the same guard in
tests/test_map_source_honesty.py.)"""
import re
from pathlib import Path

HTML = (Path(__file__).resolve().parents[1] / "web" / "node_map.html").read_text(encoding="utf-8")


def _body(name):
    m = re.search(rf"\n    (?:async )?function {name}\(.*?\n    }}\n", HTML, re.S)
    assert m, f"function {name} not found"
    return m.group(0)


def test_demo_nodes_load_only_behind_the_demo_param():
    body = _body("refreshNodes")
    assert "Honolulu Gateway" not in body
    calls = [m.start() for m in re.finditer(r"loadNodes\(DEMO_GEOJSON\)", HTML)]
    assert len(calls) == 1
    guard = body[:body.index("loadNodes(DEMO_GEOJSON)")]
    assert "has('demo')" in guard[guard.rindex("if ("):]


def test_a_failed_fetch_says_blind_and_keeps_the_last_good_markers():
    body = _body("refreshNodes")
    tail = body[body.index("updateApiStatus(false"):]
    assert tail.rstrip().endswith("showMapBlind(failReason);\n    }")
    stray = [ln.strip() for ln in tail.splitlines() if "loadNodes(" in ln
             and "DEMO_GEOJSON" not in ln and "params.get('data')" not in ln]
    assert not stray, f"a failed fetch still replaces markers: {stray}"
    for marker in ("params.get('data')", "loadNodes(DEMO_GEOJSON)"):
        seg = tail[tail.index(marker):]
        assert "showMapBlind(" in seg[:seg.index("return;")], f"{marker} path does not say blind"


def test_a_good_fetch_clears_the_blind_state():
    ok = _body("refreshNodes")
    ok = ok[ok.index("if (response.ok)"):]
    assert "clearMapBlind(" in ok[:ok.index("return;")]


def _code(name):
    """Function body without comments or whitespace runs."""
    return " ".join(re.sub(r"(?m)^\s*//.*$", "", _body(name)).split())


def test_the_whole_failure_path_is_pinned():
    """Substring checks passed with the demo guard INVERTED (review r1), so the
    text from the HTTP-error branch to the end is compared whole."""
    code = _code("refreshNodes")
    assert code[code.index("failReason = `HTTP"):] == " ".join("""
        failReason = `HTTP ${response.status}`; updateApiStatus(false, failReason); }
        catch (e) { failReason = e.message || 'fetch failed'; updateApiStatus(false, failReason); }
        const params = new URLSearchParams(window.location.search);
        if (params.has('data')) { try {
        loadNodes(JSON.parse(decodeURIComponent(params.get('data'))));
        showMapBlind(failReason + ' \u2014 showing the ?data= payload from the URL, not live nodes');
        return; } catch (e) { /* bad data */ } }
        if (params.has('demo')) { loadNodes(DEMO_GEOJSON);
        showMapBlind(failReason + ' \u2014 showing DEMO nodes (?demo=1), not live nodes');
        return; }
        showMapBlind(failReason); }""".split())


def test_a_malformed_body_is_refused_before_it_is_stored():
    code = _code("loadNodes")
    assert "!Array.isArray(geojson.features)" in code
    assert code.index("throw new Error(") < code.index("state.currentGeoJSON =")


def test_blind_state_is_shown_and_cleared():
    assert re.search(r"\.map-blind\s+\.leaflet-marker-pane", HTML)
    show, clear = _code("showMapBlind"), _code("clearMapBlind")
    for need in ("if (!state.blindSince) state.blindSince = new Date();", "state.markers.size",
                 "document.body.appendChild(banner);", "${reason}",
                 "document.body.classList.add('map-blind');"):
        assert need in show, need
    for need in ("state.blindSince = null;", "document.body.classList.remove('map-blind');", "banner.remove();"):
        assert need in clear, need
