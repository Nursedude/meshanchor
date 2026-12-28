"""Every HTML page of the map says which code may run in it (MAP-OFF).

The policy is added where the headers end, so a page opened with a query, a
folder listing and an error page have it too: MeshForge set it route by route
and `los_visualization.html?latA=...` went out without one.

The browser tests run the real pages in headless chromium and listen for the
browser's own `securitypolicyviolation` events.
"""
import json
import re
import shutil
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import utils.map_http_handler as mh  # noqa: E402
from test_map_offline import (  # noqa: E402
    NODES, WEB, _browser_test, _dump_dom, _OfflineHandler)
from utils.map_data_service import _make_http_server  # noqa: E402
from utils.map_http_handler import MapRequestHandler  # noqa: E402

LOS = "/los_visualization.html?latA=19.5&lonA=-155.9&latB=19.6&lonB=-155.8"
PAGES = ["/", LOS, "/fleet", "/fleet/monitor", "/login"]
HTML = PAGES + ["/index.html", "/node_map.html", "/node_map.html?x=1", "/los_visualization.html",
                "/fleet.html", "/fleet.html?x=1", "/fleet/truth", "/js/", "/no-such-page.html",
                "/no-such-file"]
_FLEET_PAGES = ("/fleet", "/fleet/monitor", "/fleet/truth")


class _Handler(_OfflineHandler):
    """Pages and files only; every data endpoint is a stub."""

    rollup: dict = {}

    def _dispatch_get(self):
        path = self.path.split("?")[0].rstrip("/")
        if path == "/fleet/rollup" and self.rollup:
            self._serve_json(self.rollup)
        elif path.startswith("/fleet/") and path not in _FLEET_PAGES:
            self._serve_json({"error": "not in this test"}, status=503)
        else:
            super()._dispatch_get()


@pytest.fixture
def box():
    srv = _make_http_server("127.0.0.1", 0)
    srv.RequestHandlerClass = _Handler
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()
    t.join(timeout=5)


def _headers(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status, r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.headers


def _directives(csp):
    return dict(p.strip().split(" ", 1) for p in csp.split(";") if p.strip())


# --------------------------------------------------------------- the header
@pytest.mark.parametrize("path", HTML)
def test_every_html_answer_carries_one_policy(box, path):
    status, headers = _headers(box + path)
    assert headers.get_content_type() == "text/html", (status, path)
    got = headers.get_all("Content-Security-Policy") or []
    assert len(got) == 1, f"{path}: {len(got)} policies"
    d = _directives(got[0])
    for name in ("script-src", "style-src", "default-src"):
        assert "http" not in d.get(name, ""), (path, name, d[name])
    assert "*" not in got[0] and d["frame-ancestors"] == "'none'"
    assert headers.get_all("X-Content-Type-Options") == ["nosniff"]
    assert headers.get_all("X-Frame-Options") == ["DENY"]


@pytest.mark.parametrize("path", ["/sw-tiles.js", "/js/basemap.js", "/api/nodes/geojson"])
def test_an_answer_that_is_not_a_page_has_none(box, path):
    """A policy on sw-tiles.js would govern the worker and stop its tile fetches."""
    status, headers = _headers(box + path)
    assert status == 200 and headers.get("Content-Security-Policy") is None


def test_the_meshtastic_web_client_is_left_as_it_is(box, tmp_path, monkeypatch):
    """Not our page: our policy is not written for what it loads."""
    import utils._map_radio_endpoints as radio
    (tmp_path / "index.html").write_text("<html><head></head><body>client</body></html>")
    monkeypatch.setattr(radio, "MESHTASTICD_WEB_DIR", str(tmp_path))
    # without a proxy the route redirects to the radio's own port
    monkeypatch.setattr(_Handler, "api_proxy", object())
    monkeypatch.setattr(_Handler, "_dispatch_get", MapRequestHandler._dispatch_get)
    status, headers = _headers(box + "/mesh/index.html")
    assert status == 200 and headers.get("Content-Security-Policy") is None


def test_a_page_with_a_query_is_not_kept_by_the_browser(box):
    assert "no-store" in _headers(box + LOS)[1].get("Cache-Control", "")


def test_only_the_fleet_monitor_may_ask_other_boxes(box):
    for path in HTML:
        csp = _headers(box + path)[1]["Content-Security-Policy"]
        d = _directives(csp)
        connect = d.get("connect-src", d["default-src"]).split()
        assert ("http:" in connect) == (path == "/fleet/monitor"), (path, connect)


def _ws_policy(monkeypatch, host, running=True):
    monkeypatch.setattr(mh, "_HAS_WS_SERVER", True)
    monkeypatch.setattr(mh, "_is_websocket_available", lambda: True)
    monkeypatch.setattr(mh, "_get_websocket_server",
                        lambda: SimpleNamespace(_running=running, port=5001))
    h = MapRequestHandler.__new__(MapRequestHandler)
    h.headers, h.path = {"Host": host}, "/"
    return h._csp_policy()


def test_the_live_updates_websocket_is_allowed(monkeypatch):
    assert "connect-src 'self' ws://192.0.2.10:5001;" in _ws_policy(monkeypatch, "192.0.2.10:5000")
    assert "ws:" not in _ws_policy(monkeypatch, "192.0.2.10:5000", running=False)


def test_a_hostile_host_header_never_reaches_the_policy(monkeypatch):
    csp = _ws_policy(monkeypatch, "evil.example; script-src *")
    assert "evil" not in csp and "connect-src 'self';" in csp


# --------------------------------------------------------------- the browser
_LISTEN = """<script>window.__refused = [];
document.addEventListener('securitypolicyviolation', (e) =>
    window.__refused.push(e.effectiveDirective + ' ' + e.blockedURI));</script>"""
_REPORT = """<script>setTimeout(async () => { %s
    const el = document.createElement('pre'); el.id = 'probe';
    el.textContent = JSON.stringify({ refused: window.__refused, planted: window.__planted || 0,
                                      asked: window.__asked || '' });
    document.body.append(el); }, 5000);</script>"""


class _Outside(BaseHTTPRequestHandler):
    """Another web server: gives a script to anybody, and JSON to any page."""

    def do_GET(self):
        js = self.path.endswith(".js")
        body = (b"window.__planted = 1;" if js else b'{"tests": []}')
        self.send_response(200)
        self.send_header("Content-Type", "text/javascript" if js else "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def outside():
    srv = HTTPServer(("127.0.0.1", 0), _Outside)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://outside.test:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()
    t.join(timeout=5)


def _open(box, path, tmp_path, monkeypatch, plant="", then=""):
    """What the browser refused on this page, with `plant` added to it."""
    browser = shutil.which("chromium") or shutil.which("chromium-browser")
    if not browser:
        pytest.skip("no headless chromium on this box — the page was NOT executed")
    web = tmp_path / "web"
    shutil.copytree(WEB, web)
    report = _REPORT % then

    def edit(html):
        assert html.count("</body>") == 1
        head = re.search(r"<head[^>]*>", html)
        return (html[:head.end()] + _LISTEN + html[head.end():]).replace(
            "</body>", plant + report + "</body>")

    for page in web.glob("*.html"):
        page.write_text(edit(page.read_text(encoding="utf-8")), encoding="utf-8")
    import utils._map_auth_endpoints as auth
    monkeypatch.setattr(auth, "_LOGIN_PAGE", edit(auth._LOGIN_PAGE))
    monkeypatch.setattr(_OfflineHandler, "web_dir", str(web))
    out, err = _dump_dom(browser, box + path, tmp_path, attempt_timeout=45.0, extra=(
        "--host-resolver-rules=MAP outside.test 127.0.0.1 , MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",
        "--window-size=1280,900", "--virtual-time-budget=8000"))
    m = re.search(r'<pre id="probe">([^<]*)<', out)
    assert m, "the probe never ran: " + err[-800:]
    return json.loads(m.group(1).replace("&gt;", ">").replace("&amp;", "&"))


@_browser_test
@pytest.mark.parametrize("path", PAGES)
def test_the_page_itself_is_refused_nothing(box, tmp_path, monkeypatch, path):
    assert _open(box, path, tmp_path, monkeypatch)["refused"] == []


@_browser_test
@pytest.mark.parametrize("path", PAGES)
def test_a_script_from_outside_does_not_run(box, outside, tmp_path, monkeypatch, path):
    said = _open(box, path, tmp_path, monkeypatch,
                 plant=f'<script src="{outside}/planted.js"></script>')
    assert said["planted"] == 0
    assert [r for r in said["refused"] if r.startswith("script-src") and "outside.test" in r], said


@_browser_test
def test_the_planted_script_does_run_without_a_policy(box, outside, tmp_path, monkeypatch):
    """The control: the two tests above would also pass if it never could."""
    monkeypatch.setattr(MapRequestHandler, "_send_security_headers", lambda self: None)
    said = _open(box, "/", tmp_path, monkeypatch,
                 plant=f'<script src="{outside}/planted.js"></script>')
    assert said["planted"] == 1 and said["refused"] == []


_ASK = "try { window.__asked = (await fetch('%s/fleet/tests')).status; } catch (e) { window.__asked = 'refused'; }"


@_browser_test
@pytest.mark.parametrize("path,want", [("/fleet/monitor", 200), ("/", "refused")])
def test_the_fleet_monitor_reads_another_box_and_the_map_does_not(
        box, outside, tmp_path, monkeypatch, path, want):
    assert _open(box, path, tmp_path, monkeypatch, then=_ASK % outside)["asked"] == want


@_browser_test
def test_the_map_still_draws_its_nodes(box, tmp_path, monkeypatch):
    said = _open(box, "/", tmp_path, monkeypatch, then=(
        "window.__asked = document.querySelectorAll('.leaflet-marker-icon').length;"))
    assert said["asked"] >= len(NODES["features"]) and said["refused"] == []
