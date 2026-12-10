"""
Map Data Service - Unified node GeoJSON from all available sources.

Collects node data from meshtasticd, MQTT, and RNS node tracker,
merges into a single GeoJSON FeatureCollection, and optionally
serves via HTTP for the live map to consume.

Usage:
    # Collector only (for TUI integration)
    from utils.map_data_service import MapDataCollector
    collector = MapDataCollector()
    geojson = collector.collect()

    # Full HTTP server (for browser access)
    from utils.map_data_service import MapServer
    server = MapServer(port=5000)
    server.start()  # Serves map + API at http://localhost:5000

This module provides the main server class and CLI. The implementation
is split across:
- map_data_collector.py: MapDataCollector class (data collection logic)
- map_http_handler.py: MapRequestHandler class (HTTP endpoint handling)
"""

# Ensure src/ is in path when running standalone
import sys
from pathlib import Path as _Path
_src_dir = _Path(__file__).resolve().parent.parent
if str(_src_dir) not in sys.path:
    sys.path.insert(0, str(_src_dir))

import json
import logging
import os
import socket
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import List, Optional

# Re-export for backward compatibility
from utils.map_data_collector import MapDataCollector
from utils.http_listener import LISTEN_BACKLOG
from utils.map_http_handler import MapRequestHandler
from utils.safe_import import safe_import

logger = logging.getLogger(__name__)


def _register_self_http_port(port) -> None:
    """Tell the rollup which port is OURS, before we serve a single request.

    ``fleet_rollup._merge_mesh_forge_blocks`` fetches a co-installed
    MeshForge's ``/fleet/slo`` from ``localhost:5000``. On a box where
    MeshAnchor's own map owns that port, that fetch is self-recursion — the
    2026-05-20 storm, which came back for ~30 days once ``/opt/meshforge`` was
    installed here as a fleet member. The rollup can only refuse it if it knows
    our port, and only this module knows it.

    Best-effort: a failure costs the recursion guard, not the server, so it
    degrades to the pre-2026-08-13 behaviour rather than refusing to bind. It
    is still a swallow, so it leaves a witness (honest_failure_modes #9) — and
    the guard is fail-OPEN by construction, which is exactly the case that must
    not be silent.
    """
    try:
        from monitoring.fleet_rollup import set_self_http_port
        set_self_http_port(port)
    except Exception as e:
        logger.warning(
            "could not register self HTTP port %s with fleet_rollup (%s: %s) "
            "— the MeshForge slo passthrough loses its self-recursion guard; "
            "watch for repeated GET /fleet/slo from localhost",
            port, type(e).__name__, e)


# Optional dependencies for WebSocket, API proxy, and message listener
_get_websocket_server, _is_websocket_available, _HAS_WEBSOCKET = safe_import(
    'utils.websocket_server', 'get_websocket_server', 'is_websocket_available'
)
_start_listener, _get_listener_status, _get_listener, _HAS_MSG_LISTENER = safe_import(
    'utils.message_listener', 'start_listener', 'get_listener_status', 'get_listener'
)
_broadcast_message, _HAS_WS_BROADCAST = safe_import(
    'utils.websocket_server', 'broadcast_message'
)

# Re-export for backward compatibility
__all__ = [
    'MapDataCollector',
    'MapRequestHandler',
    'MapServer',
    'get_all_ips',
    'get_lan_ip',
]


def get_all_ips() -> list:
    """Get all local IP addresses for this machine.

    Returns list of IPs from all interfaces, useful when machine
    has multiple networks (LAN, AREDN, VPN, etc.).
    """
    ips = []
    try:
        import subprocess
        result = subprocess.run(
            ['hostname', '-I'],
            capture_output=True,
            text=True,
            timeout=5
        )
        if result.returncode == 0:
            ips = [ip.strip() for ip in result.stdout.split() if ip.strip()]
    except Exception:
        pass

    # Fallback: try socket method
    if not ips:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(2)
            s.connect(("8.8.8.8", 80))
            ips = [s.getsockname()[0]]
            s.close()
        except Exception:
            pass

    return ips if ips else ["127.0.0.1"]


def get_lan_ip() -> str:
    """Get a local IP address for this machine.

    Returns first available IP. For machines with multiple interfaces
    (AREDN, VPN, etc.), use get_all_ips() to see all options.
    """
    ips = get_all_ips()
    return ips[0] if ips else "127.0.0.1"


def _operator_position():
    """``(lat, lon)`` from operator_position.json, or None.

    Indirection so the warm-path ranking has ONE patch point in both twins:
    MeshForge reads it through ``utils.geo_filter``; a tree without that
    module simply has no operator position to lead with.
    """
    try:
        from utils.geo_filter import _load_operator_position
    except Exception:
        return None
    try:
        return _load_operator_position()
    except Exception:
        return None


class MapHTTPServer(ThreadingHTTPServer):
    """The map's listener: one thread per request, and a burst-deep accept
    queue (H13, twin of MeshForge b60166c5 — why and the measurement:
    ``utils.http_listener``)."""

    request_queue_size = LISTEN_BACKLOG
    # daemon_threads is already True on ThreadingHTTPServer (3.7+): shutdown
    # never waits for in-flight handlers.


def _make_http_server(host: str, port: int) -> MapHTTPServer:
    """THE one way the map binds its listener (both start paths)."""
    return MapHTTPServer((host, port), MapRequestHandler)


class MapServer:
    """MeshAnchor HTTP server for network monitoring and radio control.

    Serves:
    - GET /              -> node_map.html (the live map)
    - GET /api/nodes/geojson  -> live node GeoJSON from all sources
    - GET /api/nodes/history  -> node history stats + unique nodes (24h)
    - GET /api/nodes/trajectory/<id> -> trajectory GeoJSON for a node
    - GET /api/nodes/snapshot -> historical network snapshot for playback
    - GET /api/messages/queue -> pending messages from gateway queue
    - GET /api/network/topology -> network topology for D3.js visualization
    - GET /api/status    -> server health check + history stats
    - GET /*             -> static files from web/

    Meshtastic API Proxy (MeshAnchor-owned):
    - GET  /api/v1/fromradio -> multiplexed protobuf from meshtasticd
    - PUT  /api/v1/toradio   -> forwarded to meshtasticd
    - GET  /json/nodes       -> proxied from meshtasticd
    - GET  /json/report      -> proxied from meshtasticd
    - GET  /mesh/*           -> meshtastic web client (proxied)
    - GET  /api/proxy/status -> proxy health + stats

    Radio Control API (MeshAnchor-owned):
    - GET /api/radio/info     -> radio device information
    - GET /api/radio/nodes    -> nodes from connected radio
    - GET /api/radio/channels -> channels from connected radio
    - GET /api/radio/status   -> radio connection status
    - POST /api/radio/message -> send message via radio

    WebSocket:
    - ws://localhost:5001/  -> real-time message stream

    Usage:
        server = MapServer(port=5000)
        server.start()     # Blocks
        # or
        server.start_background()  # Returns immediately
    """

    def __init__(self, port: int = 5000, host: str = "0.0.0.0",
                 cors_origins: Optional[List[str]] = None,
                 enable_message_listener: bool = True,
                 enable_websocket: bool = True,
                 websocket_port: int = 5001,
                 meshtasticd_port: int = 9443):
        """Initialize map server.

        Args:
            port: Port to listen on (default 5000)
            host: Bind address. Options:
                  - "0.0.0.0": All interfaces (default, works with AREDN/VPN/LAN)
                  - "localhost" or "127.0.0.1": Local only
                  - Specific IP: Bind to that IP only
            cors_origins: CORS allowed origins. Options:
                  - None: Allow all origins (*) - best for LAN/AREDN access
                  - List: Only allow specified origins, e.g.,
                    ["http://localhost", "http://192.168.1."]
            enable_message_listener: Start MessageListener for inbound messages (default True)
            enable_websocket: Start WebSocket server for real-time message push (default True)
            websocket_port: WebSocket server port (default 5001)
            meshtasticd_port: meshtasticd web port (default 9443)
        """
        self.port = port
        self.host = host
        self.cors_origins = cors_origins
        self.enable_message_listener = enable_message_listener
        self.enable_websocket = enable_websocket
        self.websocket_port = websocket_port
        self.meshtasticd_port = meshtasticd_port

        # Phase 1 of MeshCore-primary TUI rework: read the active deployment
        # profile so the collector can skip meshtasticd polling when the
        # profile disables Meshtastic (MESHCORE / RADIO_MAPS / MONITOR).
        meshtastic_enabled = True
        try:
            from utils.deployment_profiles import load_or_detect_profile
            profile = load_or_detect_profile()
            meshtastic_enabled = bool(profile.feature_flags.get("meshtastic", True))
            logger.info(
                "MapServer profile=%s meshtastic_enabled=%s",
                profile.name.value, meshtastic_enabled,
            )
        except Exception as e:
            # Defensive: never block map startup on profile detection.
            logger.warning(
                "Could not read deployment profile (%s) — defaulting "
                "meshtastic_enabled=True for backward compatibility", e,
            )

        # The map service is the ONE writer of map_nodes.geojson (MF 117aed9d).
        self.collector = MapDataCollector(meshtastic_enabled=meshtastic_enabled,
                                          persist_cache=True)
        self._server: Optional[MapHTTPServer] = None  # only via _make_http_server()
        self._terrain_warm_started = False
        self._thread: Optional[threading.Thread] = None
        self._message_listener_started = False
        self._websocket_started = False

        # Find web directory
        src_dir = Path(__file__).parent.parent
        self.web_dir = str(src_dir.parent / "web")

    def _start_websocket_server(self):
        """Start the WebSocket server for real-time message broadcast."""
        if not self.enable_websocket:
            return

        if not _HAS_WEBSOCKET:
            logger.debug("WebSocket server not available")
            print("  WebSocket: Not available")
            return

        try:
            if not _is_websocket_available():
                logger.info("WebSocket: Not available (install websockets library)")
                print("  WebSocket: Not available (pip install websockets)")
                return

            ws_server = _get_websocket_server(port=self.websocket_port)
            if ws_server.start():
                self._websocket_started = True
                logger.info(f"WebSocket server started on port {self.websocket_port}")
                print(f"  WebSocket: ws://localhost:{self.websocket_port}/")
            else:
                logger.warning("WebSocket server failed to start")
                print("  WebSocket: Failed to start")

        except Exception as e:
            logger.warning(f"Error starting WebSocket server: {e}")

    def _stop_websocket_server(self):
        """Stop the WebSocket server."""
        if not self._websocket_started:
            return

        try:
            from utils.websocket_server import stop_websocket_server
            stop_websocket_server()
            self._websocket_started = False
            logger.info("WebSocket server stopped")
        except Exception as e:
            logger.debug(f"Error stopping WebSocket server: {e}")

    def _check_mqtt_available(self) -> bool:
        """Check if mosquitto MQTT broker is available for message listening.

        Uses check_service (SSOT for systemd) with port fallback for
        non-systemd installations.
        """
        try:
            from utils.service_check import check_service, check_port
            status = check_service('mosquitto')
            if status.available:
                return True
            # mosquitto may run outside systemd — check port directly
            return check_port(1883)
        except ImportError:
            import socket
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.settimeout(2)
                result = sock.connect_ex(('localhost', 1883))
                sock.close()
                return result == 0
            except OSError:
                return False

    def _start_message_listener(self):
        """Start the MessageListener for receiving inbound mesh messages.

        Prefers MQTT mode to avoid TCP contention with meshtasticd's
        web UI — fromradio is single-consumer (Issue #17).
        """
        if not self.enable_message_listener:
            return

        if not _HAS_MSG_LISTENER:
            logger.debug("MessageListener not available")
            print("  Message RX: Not available")
            return

        try:
            # Prefer MQTT mode — avoids TCP contention with web UI
            mqtt_available = self._check_mqtt_available()
            if mqtt_available:
                success = _start_listener(host="localhost", mode="mqtt")
                mode_label = "MQTT"
            else:
                logger.info(
                    "MQTT not available, falling back to TCP listener "
                    "(may cause 'waiting for delivery' in web UI at :9443)"
                )
                success = _start_listener(host="localhost", mode="tcp")
                mode_label = "TCP"

            if success:
                self._message_listener_started = True
                logger.info(f"MessageListener started ({mode_label})")
                print(f"  Message RX: Enabled ({mode_label})")

                # Register WebSocket broadcast callback
                self._register_websocket_callback()
            else:
                status = _get_listener_status()
                logger.warning(f"MessageListener failed to start: {status.get('error', 'unknown')}")
                print("  Message RX: Failed to start (check meshtasticd/mosquitto)")
        except Exception as e:
            logger.warning(f"Error starting MessageListener: {e}")

    def _register_websocket_callback(self):
        """Register callback to broadcast messages to WebSocket clients."""
        if not self._websocket_started:
            return

        if not _HAS_MSG_LISTENER or not _HAS_WS_BROADCAST:
            logger.debug("Could not register WebSocket callback: dependencies not available")
            return

        try:
            listener = _get_listener()

            def on_message(msg_data):
                """Callback to broadcast messages to WebSocket clients."""
                _broadcast_message(msg_data)

            listener.add_callback(on_message)
            logger.info("WebSocket broadcast callback registered")

        except Exception as e:
            logger.warning(f"Error registering WebSocket callback: {e}")

    def _stop_message_listener(self):
        """Stop the MessageListener."""
        if not self._message_listener_started:
            return

        try:
            from utils.message_listener import stop_listener
            stop_listener()
            self._message_listener_started = False
            logger.info("MessageListener stopped")
        except Exception as e:
            logger.debug(f"Error stopping MessageListener: {e}")

    def _stop_all_services(self):
        """Stop all background services (MessageListener, WebSocket,
        periodic refresh)."""
        self._stop_message_listener()
        self._stop_websocket_server()
        try:
            self.collector.stop_periodic_refresh()
        except Exception as e:
            logger.debug(f"Error stopping periodic refresh: {e}")
        # Last-known cache is written at most every 30 min; flush the latest
        # snapshot once on stop so a clean restart replays current state.
        try:
            if not self.collector.flush_cache():
                logger.warning("Last-known cache flush on stop failed")
        except Exception as e:
            logger.warning(f"Last-known cache flush on stop failed: {e}")

    def start(self):
        """Start server (blocking)."""
        MapRequestHandler.collector = self.collector
        MapRequestHandler.web_dir = self.web_dir
        MapRequestHandler.allowed_origins = self.cors_origins

        # Start WebSocket server first (so callback can be registered)
        self._start_websocket_server()

        # Start message listener for inbound messages
        self._start_message_listener()

        # MapHTTPServer (ThreadingHTTPServer): one thread per request so a slow
        # endpoint (e.g. large /api/map/geojson under fleet load) no longer
        # blocks subsequent requests. Its daemon threads keep hanging workers
        # from preventing shutdown; a 128-deep accept queue holds a burst (H13).
        self._server = _make_http_server(self.host, self.port)
        _register_self_http_port(self.port)
        logger.info(f"Map server starting on http://{self.host}:{self.port}")
        print(f"MeshAnchor NOC Server running on port {self.port}")
        if self.host == "0.0.0.0":
            # Show all available IPs when binding to all interfaces
            ips = get_all_ips()
            print("  Access via any of these URLs:")
            for ip in ips:
                print(f"    NOC Map:     http://{ip}:{self.port}/")
                print(f"    Mesh Client: https://{ip}:{self.meshtasticd_port}/ (native)")
        elif self.host in ("127.0.0.1", "localhost"):
            print(f"  NOC Map:     http://localhost:{self.port}/")
            print(f"  Mesh Client: https://localhost:{self.meshtasticd_port}/ (native)")
        else:
            print(f"  NOC Map:     http://{self.host}:{self.port}/")
            print(f"  Mesh Client: https://{self.host}:{self.meshtasticd_port}/ (native)")
        print("  Press Ctrl+C to stop")
        self._start_terrain_warm()

        try:
            self._server.serve_forever()
        except KeyboardInterrupt:
            print("\nShutting down map server...")
            self._stop_all_services()
            self._server.shutdown()

    # Class-level so a server built without __init__ (tests) still has it.
    _terrain_warm_lock = threading.Lock()

    _WARM_EXCLUDED_ORIGINS = frozenset({
        "meshcore_public", "aredn_worldmap", "public_fallback",
        "mqtt_global", "federation",
    })

    def _terrain_warm_points(self):
        """(lat, lon) pairs worth warming tiles for: this box's OWN nodes.

        Local-origin features only (never the public bulk feeds), (0, 0)
        dropped (a null-island position from any source wants nine tiles
        of ocean), ranked so the DENSEST tiles come first — the budget
        goes to where this box's nodes actually are. When an
        operator_position.json exists, that position leads the list.
        """
        geojson = getattr(self.collector, "_cached_geojson", None) or {}
        points = []
        for feat in geojson.get("features") or []:
            if not isinstance(feat, dict):
                continue
            props = feat.get("properties") or {}
            origin = props.get("source_origin") or ""
            if origin in self._WARM_EXCLUDED_ORIGINS and not props.get("is_local"):
                continue
            geom = feat.get("geometry") if isinstance(feat.get("geometry"), dict) else None
            coords = geom.get("coordinates") if geom else None
            if not (isinstance(coords, (list, tuple)) and len(coords) >= 2):
                continue
            try:
                lat, lon = float(coords[1]), float(coords[0])
            except (TypeError, ValueError):
                continue
            if not (lat == lat and lon == lon) or (abs(lat) < 1e-6 and abs(lon) < 1e-6):
                continue
            points.append((lat, lon))
        # Rank by how many nodes share each 1-degree tile, densest first,
        # keeping one representative point per tile.
        by_tile = {}
        for lat, lon in points:
            key = (int(lat // 1), int(lon // 1))
            by_tile.setdefault(key, []).append((lat, lon))
        ranked = [pts[0] for _, pts in sorted(by_tile.items(),
                                              key=lambda kv: -len(kv[1]))]
        op = _operator_position()
        if op:
            ranked.insert(0, (float(op[0]), float(op[1])))
        return ranked, len(points)

    def _warm_terrain_tiles(self):
        """Fetch the SRTM tiles around this box's OWN nodes, once, off the request thread.

        Companion to the 2026-09-14 security pass: the HTTP request path no
        longer downloads (an unauthenticated client must not pick what this
        box fetches), so the tiles a box actually needs — the ones under and
        around its known local node positions — arrive here instead. Bounded
        by ``MESHFORGE_SRTM_WARM_MAX`` tiles per start (default 9; 0
        disables) and a 2 GiB free-disk floor inside ``warm_tiles``. Runs
        ONCE per process (guarded), never fatal. The operator's lever for
        more is ``scripts/srtm_warm.py``.
        """
        with self._terrain_warm_lock:
            if getattr(self, "_terrain_warm_started", False):
                return
            self._terrain_warm_started = True
        try:
            max_tiles = int(os.environ.get("MESHFORGE_SRTM_WARM_MAX", "9"))
        except ValueError:
            max_tiles = 9
        if max_tiles <= 0:
            logger.info("SRTM warm: disabled (MESHFORGE_SRTM_WARM_MAX=%s)", max_tiles)
            return
        try:
            from utils._map_node_endpoints import _HAS_TERRAIN, _terrain_provider
            if not _HAS_TERRAIN:
                return
            ranked, n_local = self._terrain_warm_points()
            if not ranked:
                logger.info("SRTM warm: no positioned LOCAL nodes yet; nothing to warm")
                return
            summary = _terrain_provider().warm_tiles(ranked, max_tiles=max_tiles)
            logger.info(
                "SRTM warm: %d local node(s) in %d tile(s) -> %d wanted; cached %d, "
                "downloaded %d, failed %d, over-budget %d, disk-floor %d",
                n_local, len(ranked), len(summary["wanted"]), len(summary["cached"]),
                len(summary["downloaded"]), len(summary["failed"]),
                len(summary["skipped_budget"]), len(summary["skipped_disk"]),
            )
        except Exception as e:
            logger.warning("SRTM warm failed (non-fatal): %s", e)

    def _start_terrain_warm(self):
        """Warm SRTM tiles once the first collect has populated node positions.

        MeshAnchor's server has no warm-up thread to ride (MeshForge kicks
        this from its warmup-cache-watcher), so a one-shot daemon thread
        waits for ``collector._cached_geojson`` — bounded at 20 minutes —
        then calls the same bounded ``_warm_terrain_tiles``.
        """
        def _wait_then_warm():
            gate = threading.Event()
            for _ in range(240):  # 240 x 5 s = 20 min
                if getattr(self.collector, "_cached_geojson", None) is not None:
                    break
                gate.wait(5)
            self._warm_terrain_tiles()

        threading.Thread(target=_wait_then_warm, daemon=True, name="srtm-warm").start()

    def start_background(self):
        """Start server in background thread."""
        MapRequestHandler.collector = self.collector
        MapRequestHandler.web_dir = self.web_dir
        MapRequestHandler.allowed_origins = self.cors_origins

        # Start WebSocket server first (so callback can be registered)
        self._start_websocket_server()

        # Start message listener for inbound messages
        self._start_message_listener()

        self._server = _make_http_server(self.host, self.port)
        # BEFORE serve_forever: the guard must be armed before the first
        # request can reach slo_view, or the storm gets a head start.
        _register_self_http_port(self.port)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        logger.info(f"Map server running in background on port {self.port}")

        # Periodic _collect_locked() driver. Without this, boxes whose
        # map UI isn'''t visited freeze their node-history at the last
        # visit. Verified 2026-05-20 on meshanchor-server (8.5 d stall).
        # Setting ``periodic_refresh_seconds: 0`` in map_settings.json
        # disables (tests, externally-driven boxes).
        try:
            self.collector.start_periodic_refresh()
        except Exception as e:
            logger.warning(
                "Periodic refresh start failed (non-fatal): %s", e,
            )
        self._start_terrain_warm()

    def stop(self):
        """Stop the server."""
        self._stop_all_services()
        if self._server:
            self._server.shutdown()
            self._server = None
        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None

    @property
    def url(self) -> str:
        """Get the server URL."""
        host = self.host
        if host == "0.0.0.0":
            host = "localhost"
        return f"http://{host}:{self.port}"


def _apply_extra_trusted_networks(cors_origins, path=None):
    """Merge /etc/meshanchor/trusted_networks into the read gate's origins.

    Absent file = nothing added (the common case). Unreadable file = logged
    WARNING and nothing added (fail CLOSED: the gate keeps its narrower set).
    Every refused line is logged. Counts land on MapRequestHandler for
    /api/status — the networks themselves never do (MF015)."""
    from utils.map_http_handler import (MapRequestHandler, TRUSTED_NETWORKS_FILE,
                                        load_extra_trusted_networks)
    path = path or TRUSTED_NETWORKS_FILE
    MapRequestHandler.extra_networks = {"state": "absent", "accepted": 0, "refused": 0}
    try:
        text = open(path, encoding="utf-8").read()
    except FileNotFoundError:
        return cors_origins
    except OSError as e:
        logger.warning("trusted networks file %s unreadable (%s) — gate unchanged", path, e)
        MapRequestHandler.extra_networks = {"state": "unreadable", "accepted": 0, "refused": 0}
        return cors_origins
    origins, refused = load_extra_trusted_networks(text)
    for why in refused:
        logger.warning("trusted networks file %s REFUSED %s", path, why)
    if origins:
        logger.info("trusted networks file %s: %d extra /24(s) trusted by the read gate",
                    path, len(origins))
    MapRequestHandler.extra_networks = {"state": "ok", "accepted": len(origins),
                                        "refused": len(refused)}
    return (list(cors_origins or []) + origins) if origins else cors_origins


def main():
    """Run the map server standalone.

    Designed for both interactive use and systemd service deployment.

    Examples:
        # Interactive
        python -m utils.map_data_service

        # As service
        python -m utils.map_data_service --daemon

        # Collect GeoJSON only
        python -m utils.map_data_service --collect-only
    """
    import argparse
    import signal

    parser = argparse.ArgumentParser(
        description="MeshAnchor Live Map Server - NOC Web Interface",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python -m utils.map_data_service           # Start on port 5000
  python -m utils.map_data_service -p 8080   # Use custom port
  python -m utils.map_data_service --daemon  # Run as background service
  python -m utils.map_data_service --status  # Check if running
  python -m utils.map_data_service --collect-only  # Just get GeoJSON
        """
    )
    parser.add_argument("-p", "--port", type=int, default=5000,
                        help="HTTP port (default: 5000)")
    parser.add_argument("--websocket-port", type=int, default=5001,
                        help="WebSocket port (default: 5001). Override when "
                             "coexisting with another :5001 owner.")
    parser.add_argument("--host", default="0.0.0.0",
                        help="Bind address (default: 0.0.0.0 for all interfaces)")
    parser.add_argument("--collect-only", action="store_true",
                        help="Just collect and print GeoJSON, then exit")
    parser.add_argument("--daemon", action="store_true",
                        help="Run in daemon mode (for systemd)")
    parser.add_argument("--status", action="store_true",
                        help="Check if map server is running")
    parser.add_argument("--pid-file", type=str,
                        default="/run/meshanchor/map-server.pid",
                        help="PID file location (default: /run/meshanchor/map-server.pid)")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="Enable verbose logging")
    # CORS allowlist for cross-origin browser fetches. The fleet
    # dashboard is hosted from whichever box runs MA at :5000 (typically
    # meshanchor-server) and fetches /fleet/logs etc. from every peer
    # in fleet.json — including MA dev surfaces on :5002. Without a
    # LAN-permissive allowlist, the browser rejects every cross-origin
    # response and the dashboard surfaces "TypeError: Failed to fetch".
    # Prefix-matched (see MapRequestHandler._send_cors_header).
    parser.add_argument("--cors-origins", type=str, default=None,
                        help="Comma-separated CORS allowlist (prefix match). "
                             "Default: localhost-only.")
    args = parser.parse_args()

    cors_origins = None
    if args.cors_origins:
        cors_origins = [o.strip() for o in args.cors_origins.split(",")
                        if o.strip()]

    # Configure logging — use canonical logging_config
    from utils.logging_config import setup_logging
    log_level = logging.DEBUG if args.verbose else logging.INFO
    setup_logging(level=log_level)
    cors_origins = _apply_extra_trusted_networks(cors_origins)

    # Status check
    if args.status:
        return _check_server_status(args.port)

    # Collect-only mode
    if args.collect_only:
        collector = MapDataCollector()
        geojson = collector.collect()
        print(json.dumps(geojson, indent=2))

        # Summary to stderr so it doesn't pollute JSON output
        import sys
        props = geojson.get("properties", {})
        print(f"\n# {len(geojson['features'])} nodes with position", file=sys.stderr)
        print(f"# {props.get('nodes_without_position_count', 0)} nodes without position", file=sys.stderr)
        print(f"# Sources: {props.get('sources', {})}", file=sys.stderr)
        return 0

    # Check if port is already in use
    if _is_port_in_use(args.port):
        print(f"ERROR: Port {args.port} is already in use")
        print(f"  Check: lsof -i :{args.port}")
        print(f"  Or use: --port <different_port>")
        return 1

    # Daemon mode - write PID file for service management
    if args.daemon:
        _write_pid_file(args.pid_file)

    # Create and start server
    server = MapServer(
        port=args.port,
        host=args.host,
        websocket_port=args.websocket_port,
        cors_origins=cors_origins,
    )

    # Signal handlers for graceful shutdown.
    #
    # IMPORTANT: server.start() runs serve_forever() on the MAIN thread, and
    # Python delivers signals to the main thread. Calling server.stop() (which
    # calls BaseServer.shutdown()) directly in the handler would DEADLOCK:
    # shutdown() blocks until the serve_forever() loop observes the stop flag,
    # but that loop *is* this thread, now parked inside the handler. systemd
    # then SIGKILLs after TimeoutStopSec on every stop/restart. Offload the
    # stop to a separate thread so the main thread's serve_forever() unwinds
    # naturally and main() returns through its finally. (Mirrors the MeshForge
    # Issue #61 fix.)
    _shutdown_started = threading.Event()

    def handle_signal(signum, frame):
        sig_name = signal.Signals(signum).name
        print(f"\nReceived {sig_name}, shutting down...")
        if _shutdown_started.is_set():
            return  # a second signal arrived mid-shutdown — ignore
        _shutdown_started.set()
        _spawn_shutdown(server, args.pid_file)

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    try:
        server.start()
    finally:
        _remove_pid_file(args.pid_file)

    return 0


def _is_port_in_use(port: int) -> bool:
    """Check if a port is already in use."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(1)
        result = sock.connect_ex(('localhost', port))
        sock.close()
        return result == 0
    except Exception:
        return False


def _check_server_status(port: int) -> int:
    """Check if map server is running and report status."""
    if _is_port_in_use(port):
        print(f"MeshAnchor Map Server is running on port {port}")
        # Try to get status from API
        try:
            import urllib.request
            with urllib.request.urlopen(f"http://localhost:{port}/api/status", timeout=2) as resp:
                data = json.loads(resp.read().decode())
                print(f"  Collector: {'active' if data.get('collector') else 'inactive'}")
                if data.get('radio'):
                    radio = data['radio']
                    print(f"  Radio: {radio.get('mode', 'unknown')} "
                          f"({'connected' if radio.get('connected') else 'disconnected'})")
        except Exception:
            pass
        return 0
    else:
        print(f"MeshAnchor Map Server is not running on port {port}")
        return 1


def _write_pid_file(pid_file: str) -> None:
    """Write PID file for service management."""
    try:
        pid_dir = Path(pid_file).parent
        pid_dir.mkdir(parents=True, exist_ok=True)
        with open(pid_file, 'w') as f:
            f.write(str(os.getpid()))
        logger.debug(f"PID file written: {pid_file}")
    except PermissionError:
        # Running as non-root, use alternative location
        alt_pid = Path("/tmp/meshanchor-map-server.pid")
        with open(alt_pid, 'w') as f:
            f.write(str(os.getpid()))
        logger.debug(f"PID file written: {alt_pid}")
    except Exception as e:
        logger.warning(f"Could not write PID file: {e}")


def _remove_pid_file(pid_file: str) -> None:
    """Remove PID file on shutdown."""
    for path in [pid_file, "/tmp/meshanchor-map-server.pid"]:
        try:
            Path(path).unlink(missing_ok=True)
        except Exception:
            pass


def _spawn_shutdown(server, pid_file: str) -> threading.Thread:
    """Run server.stop() on a separate daemon thread and return it.

    Called from the SIGTERM/SIGINT handler. server.stop() calls
    BaseServer.shutdown(), which blocks until the serve_forever() loop
    observes the stop flag — and serve_forever() runs on the main thread,
    which is the thread the signal handler executes on. Calling stop()
    inline would therefore deadlock. Offloading it lets the main thread's
    serve_forever() unwind so main() returns cleanly. See handle_signal in
    main() and the MeshForge Issue #61 fix.
    """
    def _do_shutdown():
        try:
            server.stop()
        except Exception as e:
            logger.error("Error during map server shutdown: %s", e)
        finally:
            _remove_pid_file(pid_file)

    t = threading.Thread(target=_do_shutdown, name="map-shutdown", daemon=True)
    t.start()
    return t


if __name__ == "__main__":
    import sys
    sys.exit(main() or 0)
