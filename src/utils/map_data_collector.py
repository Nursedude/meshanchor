"""
Map Data Collector - Unified node GeoJSON from all available sources.

Collects node data from meshtasticd, MQTT, RNS node tracker, and AREDN,
merges into a single GeoJSON FeatureCollection.

This module provides the data collection logic. For the HTTP server,
see map_data_service.py.

Usage:
    from utils.map_data_collector import MapDataCollector
    collector = MapDataCollector()
    geojson = collector.collect()
"""

import json
import logging
import math
import os
import socket
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

from utils.stamp_age import FUTURE_SLOP_S, fmt_secs

#: Cache files are served only when their mtime age is >= -FUTURE_SLOP_S.
#: A negative age (box clock came back BEHIND the file — RTC-less Pi) passed
#: ``age < max_age`` and served the MQTT / node_cache / rns caches as fresh
#: (hfm #6; MeshForge port 12-18). One WARNING per episode per path (hfm #9),
#: re-armed by a sane read so the journal is not written every collect.
MQTT_CACHE_FRESH_S = 300.0
_FUTURE_WARNED: set = set()


def _future_mtime(path, age: float) -> bool:
    """True when ``path``'s mtime is ahead of the clock beyond the slop."""
    key = str(path)
    if age < -FUTURE_SLOP_S:
        if key not in _FUTURE_WARNED:
            _FUTURE_WARNED.add(key)
            logger.warning(
                "%s mtime is %s in the future — box clock went backward? "
                "Not served until the clock catches up (clock artifact).",
                key, fmt_secs(-age))
        return True
    _FUTURE_WARNED.discard(key)
    return False

# --- Imports ---
from utils.safe_import import safe_import

from utils.paths import get_real_user_home
from utils.common import SettingsManager
from gateway.node_tracker import get_node_tracker
from monitoring.mqtt_subscriber import get_local_subscriber
from utils.aredn import AREDNScanner, AREDNClient
from utils._map_source_gaps import MapSourceGapsMixin

# External/optional dependencies
_RNS, _HAS_RNS = safe_import('RNS')
_msgpack, _HAS_MSGPACK = safe_import('msgpack')

#: A Meshtastic node is "online" if heard within this window: FIRMWARE'S rule,
#: v2.7.26.54e0d8d src/mesh/NodeDB.cpp:1692
#:     #define NUM_ONLINE_SECS (60 * 60 * 2) // 2 hrs to consider someone offline
#: Healthy nodes broadcast every 15 min - 3 h; a 15-min window drew them offline
#: in between. MeshForge's map has the same constant; change both or neither.
FIRMWARE_ONLINE_WINDOW_S = 60 * 60 * 2


# Last-known cache (single owner, throttled save, witness): _map_last_known_cache.
# Port of MeshForge 117aed9d (2026-12-02).
from utils._map_last_known_cache import LastKnownCache  # noqa: E402
from utils._map_collector_rns import RNSDataCollectorMixin
from utils._map_collector_meshtastic import MeshtasticDataCollectorMixin
from utils._map_collector_meshcore_public import MeshCorePublicCollectorMixin
from utils._map_collector_config import MapCollectorConfigMixin
from utils.meshcore_positions import get_position_store
from utils.peer_radio_heard import strip_radio_stamp


class MapDataCollector(
    MeshtasticDataCollectorMixin,
    RNSDataCollectorMixin,
    MeshCorePublicCollectorMixin,
    MapCollectorConfigMixin,
    MapSourceGapsMixin,
):
    """Collects node data from all available sources into unified GeoJSON.

    Sources (tried in order, all merged):
    1. meshtasticd TCP (localhost:4403) - local mesh nodes
    2. MQTT subscriber - global/regional nodes
    3. Node tracker cache - previously discovered RNS + Meshtastic nodes
    4. Last-known cache - persisted state from previous runs

    Settings (in ~/.config/meshanchor/map_settings.json):
    - node_cache_max_age_hours: Max age for node_cache.json (default: 48)
    - rns_cache_max_age_hours: Max age for RNS temp cache (default: 1)
    - meshtastic_threshold_minutes: Minutes since heard to call a Meshtastic
      node online (default: 120 = firmware)
    - online_status_threshold_minutes: Same, for a source with no window of its
      own; Meshtastic, RNS and AREDN have theirs (default: 15)
    """

    # Default cache ages in hours
    DEFAULT_NODE_CACHE_MAX_AGE_HOURS = 48
    DEFAULT_RNS_CACHE_MAX_AGE_HOURS = 24  # Increased from 1 hour
    DEFAULT_ONLINE_THRESHOLD_MINUTES = 15
    # Per-source online thresholds (minutes) — configurable via map_settings.json
    DEFAULT_MESHTASTIC_THRESHOLD_MINUTES = FIRMWARE_ONLINE_WINDOW_S // 60
    DEFAULT_MQTT_THRESHOLD_MINUTES = 15  # no map consumer: MQTT markers are Meshtastic nodes
    DEFAULT_RNS_THRESHOLD_MINUTES = 30   # RNS announces less frequently
    DEFAULT_AREDN_THRESHOLD_MINUTES = 60  # AREDN scans are infrequent
    # Periodic background refresh — without this, _collect_locked() runs
    # only when /api/nodes/geojson is hit. A box whose map UI isn'''t
    # visited accumulates no node-history writes; the directory freezes
    # at the last visit. Verified 2026-05-20 on meshanchor-server:
    # 8.5 d stall with the daemon running, because nothing was calling
    # the trigger endpoint. 300 s keeps directory.last_seen well inside
    # the fleet-collector'''s 60 s poll budget with headroom. Set to 0 in
    # map_settings.json to disable (tests, or boxes that drive collect()
    # from elsewhere).
    DEFAULT_PERIODIC_REFRESH_SECONDS = 300
    # Meshtasticd connection defaults
    DEFAULT_MESHTASTICD_HOST = "localhost"
    DEFAULT_MESHTASTICD_PORT = 4403
    # Hard wall-clock cap on the meshtasticd TCP collect (connect + nodedb
    # sync). The meshtastic TCPInterface constructor blocks until the full
    # nodedb is received; a wedged/slow daemon can stall it up to its own
    # ~900s server-side idle timeout, and for that whole time the map
    # collector's _collect_lock is held — wedging every /api/nodes/geojson +
    # /api/network/topology request behind it (the 2026-06-23 MeshForge moc1
    # spin; ports MeshForge 9ab98bb4). The collect runs the blocking call in a
    # worker and abandons the wait after this cap, returning the rest of the
    # collect. Must exceed a box's legitimate cold sync (a CH341 USB-SPI radio:
    # 14-19s) with margin; raise in map_settings.json on a slower-radio box.
    DEFAULT_MESHTASTICD_TCP_COLLECT_TIMEOUT_SECONDS = 45
    # Daemon /radio HTTP endpoint (cross-process self-feature lookup).
    DAEMON_RADIO_URL = "http://127.0.0.1:8081/radio"
    DAEMON_RADIO_TTL_SECONDS = 10.0

    def __init__(self, cache_dir: Optional[Path] = None, enable_history: bool = True,
                 meshtastic_enabled: bool = True, meshforge_maps_enabled: bool = True,
                 persist_cache: bool = False):
        """``persist_cache``: True ONLY for the map service, the one writer of
        ``map_nodes.geojson``; every other collector reads it (refuse by
        default — see _map_last_known_cache)."""
        # Phase 1 of MeshCore-primary TUI rework: when the active deployment
        # profile disables Meshtastic, skip meshtasticd polling entirely.
        # MeshCore is treated as a first-class source via _collect_meshcore().
        self._meshtastic_enabled = meshtastic_enabled
        # Phase 6.1: optional pull from meshforge-maps' aggregated /api/nodes/geojson.
        # Defaults to True so localhost-meshforge-maps installs benefit without
        # explicit opt-in; safe even when meshforge-maps isn't running because
        # a box without it adds nothing; one that has it and gets no answer
        # says so (_map_source_gaps).
        self._meshforge_maps_enabled = meshforge_maps_enabled

        if cache_dir:
            self._cache_dir = cache_dir
        else:
            self._cache_dir = get_real_user_home() / ".local" / "share" / "meshanchor"

        self._cache_dir.mkdir(parents=True, exist_ok=True)
        self._cache_file = self._cache_dir / "map_nodes.geojson"
        self._last_known = LastKnownCache(self._cache_file, persist=persist_cache,
                                          judge=self._judge_meshtastic)
        self._last_collect: Optional[float] = None
        self._cached_geojson: Optional[Dict] = None
        # Serializes expensive collect() runs when ThreadingHTTPServer
        # dispatches concurrent requests. Without this, every worker
        # re-runs the full path_table walk + MeshCore/MQTT fetch at once.
        self._collect_lock = threading.Lock()

        # Short-TTL single-flight caches of serialized response bytes for
        # the three GIL-bound multi-MB endpoints (ported from MeshForge
        # Issues #70/#71). Without these, concurrent scrapers each repeat
        # json.dumps+gzip on the same body, stacking under the GIL until
        # /healthz stalls — the wedge the daily map-restart timer band-aids.
        # TTLs: geojson filters on the query string so it's keyed and kept
        # short (2s); topology/directory take no query params (5s).
        from utils._response_byte_cache import ResponseByteCache
        self._geojson_response_cache = ResponseByteCache(ttl_s=2.0)
        self._topology_response_cache = ResponseByteCache(ttl_s=5.0)
        self._directory_response_cache = ResponseByteCache(ttl_s=5.0)

        # Periodic background refresh state — started via
        # start_periodic_refresh() from the daemon entry point so unit
        # tests / CLI usage that construct a collector don'''t spawn a
        # surprise thread.
        self._periodic_refresh_thread: Optional[threading.Thread] = None
        self._periodic_refresh_stop = threading.Event()
        self._periodic_refresh_interval: float = 0.0

        # User-configurable cache age settings
        self._settings = SettingsManager(
            "map_settings",
            defaults={
                "node_cache_max_age_hours": self.DEFAULT_NODE_CACHE_MAX_AGE_HOURS,
                "rns_cache_max_age_hours": self.DEFAULT_RNS_CACHE_MAX_AGE_HOURS,
                "online_status_threshold_minutes": self.DEFAULT_ONLINE_THRESHOLD_MINUTES,
                "meshtasticd_host": self.DEFAULT_MESHTASTICD_HOST,
                "meshtasticd_port": self.DEFAULT_MESHTASTICD_PORT,
                "meshtasticd_tcp_collect_timeout_seconds":
                    self.DEFAULT_MESHTASTICD_TCP_COLLECT_TIMEOUT_SECONDS,
                "aredn_node_ips": [],  # e.g. ["10.54.25.1", "10.1.0.1"]
                # Per-source online thresholds (minutes)
                "meshtastic_threshold_minutes": self.DEFAULT_MESHTASTIC_THRESHOLD_MINUTES,
                "mqtt_threshold_minutes": self.DEFAULT_MQTT_THRESHOLD_MINUTES,
                "rns_threshold_minutes": self.DEFAULT_RNS_THRESHOLD_MINUTES,
                "aredn_threshold_minutes": self.DEFAULT_AREDN_THRESHOLD_MINUTES,
                # Map-serve filter: drop features older than N days at the
                # /api/nodes/geojson endpoint. 0 = no filter. Default 30 days
                # because the public meshcore.dev fetcher returns 40k+
                # historical nodes most of which are dead; without a cutoff,
                # browser cluster-index build dominates page-load time.
                "max_age_days": 30,
                # Map-serve filter: drop features outside the named region.
                # Keys: us | na | hi | eu | as | oc | world. Default ``us``
                # for North-America-band radios; switch to ``world`` to see
                # everything or ``hi``/``eu``/etc. to scope tighter.
                "region": "us",
                # Drives the periodic _collect_locked() heartbeat — see
                # DEFAULT_PERIODIC_REFRESH_SECONDS comment for the why.
                "periodic_refresh_seconds": self.DEFAULT_PERIODIC_REFRESH_SECONDS,
            },
            # The default before firmware's window (2026-12-21); a file any
            # save() ever touched carries it. A chosen value (not 15) stays.
            stale_defaults={"meshtastic_threshold_minutes": [15]},
        )

        # Daemon /radio HTTP cache — see _fetch_daemon_radio_state.
        # Cached for DAEMON_RADIO_TTL_SECONDS so concurrent map requests
        # don't hammer the daemon every collect cycle.
        self._daemon_radio_state: Optional[Dict[str, Any]] = None
        self._daemon_radio_state_at: float = 0.0

        # Track nodes without GPS for reporting
        self._nodes_without_position: List[Dict] = []
        self._total_nodes_seen: int = 0  # Total from meshtasticd (with + without GPS)

        # Node history database for position/state tracking over time
        self._history = None
        if enable_history:
            try:
                from utils.node_history import NodeHistoryDB
                db_path = self._cache_dir / "node_history.db"
                # WAL anchor only for the ONE writer (persist_cache = the map service)
                self._history = NodeHistoryDB(db_path=db_path, hold_anchor=persist_cache)
            except Exception as e:
                logger.debug(f"Node history disabled: {e}")


    def get_nodes_without_position(self) -> List[Dict]:
        """Get list of nodes that have no GPS position.

        Returns list of dicts with id, name, last_seen, network info.
        Updated after each collect() call.

        Returns a point-in-time COPY: the background collect thread resets this
        list to [] and extends it across a cycle, so a request thread reading the
        live reference could observe a half-populated / just-reset list. The copy
        gives a stable snapshot without blocking on collection. (QA deferred
        low/perf, 2026-07-06.)
        """
        return list(self._nodes_without_position)

    def collect(self, max_age_seconds: int = 30) -> Dict[str, Any]:
        """Collect nodes from all sources, merge, and return GeoJSON.

        Stale-while-revalidate: if a cached result exists but is older
        than ``max_age_seconds``, return it immediately and refresh in a
        background thread (one refresh at a time). Only the very first
        call — when no cache exists yet — blocks for a full collect
        cycle. This keeps the geojson endpoint responsive on Pi-class
        hardware where a cold collect (42k features × json.dumps + SQLite
        history writes) can take 5–17s.

        Args:
            max_age_seconds: Use cached data if collected within this
                window. Pass 0 to force a synchronous collect (used by
                tests and explicit refresh paths).

        Returns:
            GeoJSON FeatureCollection with all known nodes.
        """
        # Fast-path cache check without lock — safe because both attrs are
        # written atomically at the end of _collect_locked().
        if (self._cached_geojson and self._last_collect and
                time.time() - self._last_collect < max_age_seconds):
            return self._cached_geojson

        # max_age_seconds=0 = explicit synchronous collect (test path).
        if max_age_seconds == 0:
            with self._collect_lock:
                return self._collect_locked()

        # Stale-but-cached: serve stale, refresh in background. Use
        # non-blocking acquire so a refresh already in flight doesn't
        # spawn duplicates — the running thread will release the lock.
        if self._cached_geojson is not None:
            if self._collect_lock.acquire(blocking=False):
                threading.Thread(
                    target=self._refresh_in_background,
                    name="MapDataCollector-refresh",
                    daemon=True,
                ).start()
            return self._cached_geojson

        # Cold start (no cache yet): must block for the first collect.
        with self._collect_lock:
            if self._cached_geojson is not None:
                return self._cached_geojson
            return self._collect_locked()

    def _refresh_in_background(self) -> None:
        """Run a collect cycle, then release the lock.

        Caller must already hold ``_collect_lock`` (acquired non-blockingly
        from ``collect()``). Exceptions are logged so a transient failure
        doesn't poison subsequent refreshes.
        """
        try:
            self._collect_locked()
        except Exception:
            logger.exception("Background map data refresh failed")
        finally:
            self._collect_lock.release()

    @staticmethod
    def _tag_source_origin(features: List[Dict[str, Any]], origin: str) -> List[Dict[str, Any]]:
        """Stamp `properties.source_origin` on every feature in-place.

        Drives the directory-table tiered retention (Issue #49):
        external-bulk origins (meshcore_public, aredn_worldmap,
        mqtt_global) age out at 7d; locally-RX'd origins (local_radio,
        rns_path_table, aredn_local, mqtt_local) age out at 30d.

        The unified_tracker source produces a mix — its features can be
        either Meshtastic (local_radio) or RNS (rns_path_table); that
        method tags itself per-feature based on `properties.network`.
        Other sources are uniform per call site.

        First-tag-wins: if a feature already carries a source_origin (set
        by a higher-trust collector earlier this cycle), don't overwrite.
        """
        for f in features:
            props = f.get("properties")
            if not isinstance(props, dict):
                continue
            if not props.get("source_origin"):
                props["source_origin"] = origin
        return features

    def start_periodic_refresh(
        self, interval_seconds: Optional[float] = None,
    ) -> None:
        """Drive _collect_locked() on a fixed cadence, independent of HTTP demand.

        The cache TTL inside collect() (30 s default) only matters when a
        caller actually invokes collect(). Without a periodic driver,
        boxes whose map UI is unvisited accumulate zero node-history
        writes, freezing /api/nodes/directory at the last visit.
        Verified 2026-05-20 on meshanchor-server (8.5 d stall).

        Interval comes from ``map_settings.periodic_refresh_seconds``
        (default ``DEFAULT_PERIODIC_REFRESH_SECONDS``); pass an explicit
        value to override. 0 or negative disables. Idempotent — a second
        call stops any in-flight thread first.

        Skips ticks while another collect() holds ``_collect_lock`` so a
        slow cycle can'''t queue up backed-up refresh work.
        """
        if interval_seconds is None:
            interval_seconds = float(self._settings.get(
                "periodic_refresh_seconds",
                self.DEFAULT_PERIODIC_REFRESH_SECONDS,
            ))
        if interval_seconds <= 0:
            return
        self.stop_periodic_refresh()
        self._periodic_refresh_interval = interval_seconds
        self._periodic_refresh_stop.clear()
        self._periodic_refresh_thread = threading.Thread(
            target=self._periodic_refresh_loop,
            daemon=True,
            name="MapDataCollector-periodic-refresh",
        )
        self._periodic_refresh_thread.start()

    def stop_periodic_refresh(self) -> None:
        """Stop the periodic refresh thread. Idempotent."""
        self._periodic_refresh_stop.set()
        thread = self._periodic_refresh_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
        self._periodic_refresh_thread = None

    def _periodic_refresh_loop(self) -> None:
        while not self._periodic_refresh_stop.is_set():
            # Event.wait satisfies the MF010 lint rule (no time.sleep in
            # daemon loops) and lets stop_periodic_refresh interrupt the
            # wait without waiting for the next tick.
            if self._periodic_refresh_stop.wait(
                self._periodic_refresh_interval
            ):
                return
            if not self._collect_lock.acquire(blocking=False):
                # An on-demand collect() is in flight; skip this tick
                # rather than queue up redundant work behind it.
                continue
            try:
                self._collect_locked()
            except Exception:
                logger.exception("Periodic map data refresh failed")
            finally:
                self._collect_lock.release()

    def _collect_locked(self) -> Dict[str, Any]:
        """Actual collection body. Caller MUST hold self._collect_lock."""
        features: Dict[str, Dict] = {}  # id -> feature (dedup by id)

        # Reset per-cycle tallies — each collect starts fresh and every
        # source that surfaces position-less nodes EXTENDS the list.
        self._nodes_without_position = []
        self._total_nodes_seen = 0
        self._reset_source_gaps()

        # Source 0a: MeshCore — primary radio in MeshAnchor.
        # MeshCore advertisements don't carry GPS today, so positioned
        # MeshCore nodes are rare. Position-less nodes go to the side panel.
        meshcore_features = self._tag_source_origin(self._collect_meshcore(), "local_radio")
        for f in meshcore_features:
            fid = (f.get("properties") or {}).get("id", "") if isinstance(f, dict) else ""
            if fid:
                features[fid] = f

        # Source 0a-self: the local MeshCore radio itself. The contacts
        # iteration above only yields *discovered* nodes — the operator's
        # own NOC radio never lands there. When /radio reports advertised
        # coords, emit a synthetic feature so "this NOC" shows up on the
        # map without requiring an operator placement.
        self_feature = self._collect_meshcore_self()
        if self_feature is not None:
            self_feature = self._tag_source_origin([self_feature], "local_radio")[0]
            fid = (self_feature.get("properties") or {}).get("id", "") if isinstance(self_feature, dict) else ""
            if fid:
                features[fid] = self_feature

        # Source 0b: UnifiedNodeTracker (richest data — includes RNS + Meshtastic)
        # This is the same data source the topology view uses (378 nodes).
        # It includes nodes from RNS path table, meshtasticd, and gateway bridge.
        # Tagging is per-feature inside _collect_unified_tracker (mixed RNS + Meshtastic).
        tracker_unified_features = self._collect_unified_tracker()
        for f in tracker_unified_features:
            fid = (f.get("properties") or {}).get("id", "") if isinstance(f, dict) else ""
            if fid and fid not in features:
                features[fid] = f

        # Source 1: meshtasticd TCP — only when Meshtastic is enabled in the profile
        if self._meshtastic_enabled:
            tcp_features = self._tag_source_origin(self._collect_meshtasticd(), "local_radio")
            for f in tcp_features:
                self._place(features, f, replace=True)

            # Source 1.5: Direct USB radio — ONLY when meshtasticd is genuinely
            # ABSENT (usb-direct mode). Gating on `not tcp_features` alone was a
            # cross-subsystem cascade bug: a WEDGED meshtasticd also returns
            # empty, and the fallback then opened /dev/ttyACM0 — which on a
            # gateway/claw box is a DIFFERENT radio (e.g. dude-claw's USB
            # radio), starving it. One subsystem's wedge must not seize
            # another's hardware (the 2026-06-23 MeshForge moc1 incident; ports
            # MeshForge 232c4e60). Gate on the SERVICE state, not the result.
            direct_radio_features = []
            if not tcp_features and not self._meshtasticd_present():
                direct_radio_features = self._tag_source_origin(self._collect_direct_radio(), "local_radio")
                for f in direct_radio_features:
                    self._place(features, f, replace=True)
        else:
            # Meshtastic disabled by deployment profile — skip TCP + direct USB polls
            tcp_features = []
            direct_radio_features = []

        # Source 2: MQTT subscriber (if running). Local subscriber → mqtt_local
        # tier; external/global firehoses (when added) should tag mqtt_global.
        mqtt_features = self._tag_source_origin(self._collect_mqtt(), "mqtt_local")
        for f in mqtt_features:
            fid = (f.get("properties") or {}).get("id", "") if isinstance(f, dict) else ""
            if fid and fid not in features:
                features[fid] = f
            elif fid and fid in features:
                # Merge: prefer newer data
                self._merge_feature(features[fid], f)

        # Source 3: Node tracker cache files (locally-cached, replayed on cold start)
        tracker_features = self._tag_source_origin(self._collect_node_tracker(), "node_tracker")
        for f in tracker_features:
            self._place(features, f)

        # Source 4: AREDN mesh network
        aredn_features = self._tag_source_origin(self._collect_aredn(), "aredn_local")
        for f in aredn_features:
            fid = (f.get("properties") or {}).get("id", "") if isinstance(f, dict) else ""
            if fid and fid not in features:
                features[fid] = f

        # Source 5: RNS direct query (from rnsd path table)
        rns_direct_features = self._tag_source_origin(self._collect_rns_direct(), "rns_path_table")
        for f in rns_direct_features:
            fid = (f.get("properties") or {}).get("id", "") if isinstance(f, dict) else ""
            if fid and fid not in features:
                features[fid] = f

        # Source 5b: map.meshcore.dev public directory.
        # Operator-submitted MeshCore nodes worldwide (~42k). MeshCore has
        # no MQTT firehose, so this directory IS the live picture for
        # MeshCore. Tagged with the existing `meshcore_public` source
        # origin (already in node_history.py retention tiers; 30 days
        # retention same as aredn_worldmap).
        meshcore_public_features = self._tag_source_origin(
            self._collect_meshcore_public(), "meshcore_public",
        )
        for f in meshcore_public_features:
            fid = (f.get("properties") or {}).get("id", "") if isinstance(f, dict) else ""
            if fid and fid not in features:
                features[fid] = f

        # Source 6: meshforge-maps aggregated GeoJSON (Phase 6.1).
        # Lowest-priority external bulk source — only fills gaps. Local
        # collectors take precedence so meshforge-maps can't shadow data
        # we already have first-hand.
        if self._meshforge_maps_enabled:
            # A relayed aggregate is another box's radio, never ours (H14).
            meshforge_maps_features = self._tag_source_origin(
                strip_radio_stamp(self._collect_meshforge_maps()), "external_maps"
            )
            for f in meshforge_maps_features:
                props = f.get("properties") if isinstance(f, dict) else None
                if self._is_meshtastic(props) and not props.get("last_heard"):
                    # this aggregate sends the heard epoch as `last_seen`
                    props["last_heard"] = self._coerce_epoch(props.get("last_seen")) or None
                self._place(features, f)
        else:
            meshforge_maps_features = []

        # Every live source is in and merged: one window for Meshtastic nodes,
        # whichever path they came by. The replay below judges its own.
        self._rejudge_meshtastic(f.get("properties") for f in features.values())
        self._rejudge_meshtastic(self._nodes_without_position)

        # Source 7: Last-known cache (fill gaps). node_tracker tier — the
        # cache is whatever this box has previously seen locally.
        replayed_cache = False  # MF H12 F4: a replay is never re-saved (below)
        if not features:
            # The cache is not this cycle's radio: no H14 stamp survives it.
            cache_features = self._tag_source_origin(
                strip_radio_stamp(self._load_cache()), "node_tracker")
            for f in cache_features:
                fid = (f.get("properties") or {}).get("id", "") if isinstance(f, dict) else ""
                if fid:
                    features[fid] = f
            replayed_cache = bool(features)

        sources = self._get_source_summary(
            tcp_features, mqtt_features, tracker_features, aredn_features,
            direct_radio_features, rns_direct_features, tracker_unified_features,
            meshcore_features, meshforge_maps_features,
            meshcore_public_features,
        )
        geojson = {
            "type": "FeatureCollection",
            "features": list(features.values()),
            "properties": {
                "collected_at": datetime.now().isoformat(),
                "source_count": len(features),
                "sources": sources,
                "total_nodes": self._total_nodes_seen,
                "nodes_with_position": len(features),
                "nodes_without_position": self._nodes_without_position,
                "nodes_without_position_count": len(self._nodes_without_position),
                "online_threshold_minutes": self.get_online_threshold_seconds() // 60,
                # the window that judged every Meshtastic node; the page names it
                "meshtastic_online_window_minutes":
                    self.get_source_threshold_seconds("meshtastic") // 60,
                # sources that should be here and could not be read; the page says so
                "source_gaps": self._finish_source_gaps(),
            }
        }

        # Log collection summary for debugging
        logger.debug(
            f"MapDataCollector: {len(features)} nodes "
            f"(meshcore:{sources.get('meshcore', 0)} "
            f"unified:{sources.get('unified_tracker', 0)} "
            f"meshtasticd:{sources.get('meshtasticd', 0)} "
            f"direct_radio:{sources.get('direct_radio', 0)} "
            f"mqtt:{sources.get('mqtt', 0)} "
            f"tracker:{sources.get('node_tracker', 0)} "
            f"rns_direct:{sources.get('rns_direct', 0)} "
            f"meshcore_public:{sources.get('meshcore_public', 0)}"
            + (f" capped of {sources['meshcore_public_capped']['of']}"
               if sources.get('meshcore_public_capped') else "")
            + ")"
        )

        # Cache result
        self._cached_geojson = geojson
        self._last_collect = time.time()
        # Re-saving a REPLAY would restamp the held snapshot's age every cycle,
        # so a blind box's cache never expires at 24 h and keeps rewriting
        # 34 MB (MF H12 review F4; MA port review r1 2026-12-09). Count it.
        if not replayed_cache:
            self._save_cache(geojson)
        else:
            self._cache_replays = getattr(self, "_cache_replays", 0) + 1  # witness

        # Record to history database. Pass BOTH positioned features AND
        # position-less nodes (synthesized into geometry-less features)
        # so the directory table (Issue #49) gets a row per node we
        # heard about — including MeshCore adverts and RNS announces
        # that carry no GPS by protocol design. The observation-stream
        # writer in record_observations skips position-less rows itself
        # (it requires lat/lon for the time-series); the directory
        # writer handles them via NULL last_lat/last_lon.
        if self._history:
            history_features = list(geojson["features"])
            for entry in self._nodes_without_position:
                nid = entry.get("id")
                if not nid:
                    continue
                # Tier-aware origin tagging mirrors the per-source path:
                # MeshCore via the unified tracker is local-RX (gateway
                # bridge), RNS announces are rns_path_table, everything
                # else falls into local_radio. Position-less features
                # never came through one of the threshold-gated external
                # collectors, so they don't get external_bulk tags.
                net = (entry.get("network") or "").lower()
                if net == "rns":
                    origin = "rns_path_table"
                else:
                    origin = "local_radio"
                history_features.append({
                    "type": "Feature",
                    "geometry": {},  # explicit no-position
                    "properties": {
                        "id": nid,
                        "name": entry.get("name", nid),
                        "network": entry.get("network", "unknown"),
                        "is_online": entry.get("is_online", False),
                        "source_origin": origin,
                        # H14: without these the directory's radio_heard
                        # stays NULL for every GPS-less node; only the radio
                        # drain's stamp is ever read.
                        "radio_last_heard": entry.get("radio_last_heard"),
                        "via_mqtt": entry.get("via_mqtt", False),
                        "is_self": entry.get("is_self", False),
                    },
                })
            if history_features:
                try:
                    self._history.record_observations(history_features)
                except Exception as e:
                    logger.debug(f"History recording error: {e}")

        return geojson

    def _collect_unified_tracker(self) -> List[Dict]:
        """Collect nodes from the UnifiedNodeTracker singleton.

        The UnifiedNodeTracker is the richest data source — it merges nodes from
        RNS path table, meshtasticd, and the gateway bridge into a unified view.
        This is the same data the Topology view displays.

        Returns:
            List of GeoJSON features for nodes with valid positions.
        """
        try:
            tracker = get_node_tracker()
            geojson = tracker.to_geojson()
            features = geojson.get("features", [])

            if features:
                # Enrich with additional properties the map expects
                for f in features:
                    props = f.get("properties", {})
                    # Ensure standard fields exist
                    if "via_mqtt" not in props:
                        props["via_mqtt"] = False
                    if "hardware" not in props:
                        props["hardware"] = ""
                    if "role" not in props:
                        props["role"] = ""
                    if "source" not in props:
                        props["source"] = "unified_tracker"
                    # Tier-aware tagging for the directory (Issue #49):
                    # the unified tracker mixes RNS + Meshtastic; route
                    # each by its protocol so retention applies correctly.
                    if not props.get("source_origin"):
                        net = (props.get("network") or "").lower()
                        if net == "meshtastic":
                            props["source_origin"] = "local_radio"
                        elif net == "rns":
                            props["source_origin"] = "rns_path_table"
                        else:
                            # MeshCore via tracker is local-RX (gateway bridge);
                            # everything else falls into local_radio bucket.
                            props["source_origin"] = "local_radio"

                logger.debug(
                    f"UnifiedNodeTracker: {len(features)} nodes with position "
                    f"(total tracked: {len(tracker.get_all_nodes())})"
                )
            return features

        except Exception as e:
            logger.debug(f"UnifiedNodeTracker collection error: {e}")
            return []

    def _collect_meshcore(self) -> List[Dict]:
        """Collect nodes from MeshCore — primary radio in MeshAnchor.

        Pulls MeshCore nodes from the UnifiedNodeTracker (populated by the
        gateway bridge's meshcore_handler). Today MeshCore advertisements
        don't carry GPS, so almost all MeshCore nodes land in the
        position-less side panel served via /api/nodes/geojson properties.

        Positioned MeshCore nodes (e.g. when meshcore_py grows telemetry-
        with-position support) are returned as features and dedup'd against
        the unified-tracker source by id in _collect_locked.
        """
        try:
            tracker = get_node_tracker()
            mc_nodes = tracker.get_meshcore_nodes()
        except Exception as e:
            logger.debug(f"MeshCore tracker access error: {e}")
            return []

        if not mc_nodes:
            logger.debug("MeshCore: no nodes in tracker")
            return []

        # Operator-placed positions (~/.config/meshanchor/meshcore_positions.json).
        # MeshCore advertisements don't carry GPS, so a discovered contact
        # only lands as a map marker if either (a) the node grew telemetry-
        # with-position upstream, or (b) the operator manually pinned it
        # via the TUI. Look up by pubkey so the join is stable across
        # name changes.
        try:
            placements = get_position_store().list()
        except Exception as e:
            logger.debug(f"meshcore_positions read error: {e}")
            placements = {}

        features: List[Dict] = []
        position_less: List[Dict] = []
        placed_count = 0
        consumed_pubkeys: set = set()

        for node in mc_nodes:
            position = getattr(node, 'position', None)
            has_position = (
                position is not None
                and self._is_valid_coordinate(
                    getattr(position, 'latitude', None),
                    getattr(position, 'longitude', None),
                )
            )

            if has_position:
                features.append(self._make_feature(
                    node_id=node.id,
                    name=node.name,
                    lat=position.latitude,
                    lon=position.longitude,
                    network="meshcore",
                    is_online=node.is_online,
                    snr=node.snr,
                    rssi=node.rssi,
                    role=getattr(node, 'meshcore_role', '') or '',
                    last_seen=node.get_age_string() if hasattr(node, 'get_age_string') else '',
                ))
                continue

            pubkey = getattr(node, 'meshcore_pubkey', '') or ''
            placement = placements.get(pubkey.lower()) if pubkey else None
            if placement and self._is_valid_coordinate(
                placement.get("lat"), placement.get("lon")
            ):
                feature = self._make_feature(
                    node_id=node.id,
                    name=placement.get("name") or node.name or node.id,
                    lat=placement["lat"],
                    lon=placement["lon"],
                    network="meshcore",
                    is_online=node.is_online,
                    snr=node.snr,
                    rssi=node.rssi,
                    role=getattr(node, 'meshcore_role', '') or '',
                    last_seen=node.get_age_string() if hasattr(node, 'get_age_string') else '',
                )
                # Tag as operator-placed so the UI can distinguish hand-pinned
                # nodes from radio-broadcast positions.
                feature["properties"]["source"] = "meshcore_placed"
                feature["properties"]["placed_at"] = placement.get("set_at")
                if placement.get("notes"):
                    feature["properties"]["notes"] = placement["notes"]
                if placement.get("alt") is not None:
                    feature["properties"]["altitude"] = placement["alt"]
                features.append(feature)
                placed_count += 1
                consumed_pubkeys.add(pubkey.lower())
                continue

            last_seen = (
                node.get_age_string()
                if hasattr(node, 'get_age_string')
                else 'unknown'
            )
            position_less.append({
                "id": node.id,
                "name": node.name or node.id,
                "network": "meshcore",
                "is_online": node.is_online,
                "last_seen": last_seen,
                "role": getattr(node, 'meshcore_role', '') or '',
                "snr": node.snr,
                "rssi": node.rssi,
                "hops_away": getattr(node, 'meshcore_hops', None),
                "pubkey": pubkey,
            })

        # Surface position-less MeshCore nodes via the side-panel pipeline.
        self._nodes_without_position.extend(position_less)
        self._total_nodes_seen += len(mc_nodes)

        # Second pass: placements whose pubkey we've never heard from. The
        # operator may have pre-pinned a friend's node or a known fixed
        # install that simply hasn't broadcast within range yet. Emit it
        # as an offline operator-placed marker so it shows up on the map.
        ghost_placed = 0
        for pubkey, placement in placements.items():
            if pubkey in consumed_pubkeys:
                continue
            if not self._is_valid_coordinate(
                placement.get("lat"), placement.get("lon")
            ):
                continue
            feature = self._make_feature(
                node_id=f"meshcore:{pubkey}",
                name=placement.get("name") or f"MC-{pubkey[:8]}",
                lat=placement["lat"],
                lon=placement["lon"],
                network="meshcore",
                is_online=False,
                snr=None,
                rssi=None,
                role="",
                last_seen="never heard",
            )
            feature["properties"]["source"] = "meshcore_placed"
            feature["properties"]["placed_at"] = placement.get("set_at")
            feature["properties"]["pubkey"] = pubkey
            if placement.get("notes"):
                feature["properties"]["notes"] = placement["notes"]
            if placement.get("alt") is not None:
                feature["properties"]["altitude"] = placement["alt"]
            features.append(feature)
            ghost_placed += 1

        logger.debug(
            f"MeshCore: {len(features)} with GPS "
            f"({placed_count} operator-placed seen, "
            f"{ghost_placed} placed-not-heard), "
            f"{len(position_less)} without GPS (total: {len(mc_nodes)})"
        )
        return features

    def _fetch_daemon_radio_state(self) -> Optional[Dict[str, Any]]:
        """GET /radio from the daemon and return the ``radio`` payload.

        meshanchor-map and meshanchor-daemon are separate processes —
        in-process ``get_active_handler()`` returns None on the map side.
        Cross-process state goes through the daemon's HTTP endpoint.

        Cached for ``DAEMON_RADIO_TTL_SECONDS`` so concurrent collects
        don't pound the daemon. Returns None when the daemon is
        unreachable or the response shape is unexpected.
        """
        now = time.time()
        if (self._daemon_radio_state is not None
                and now - self._daemon_radio_state_at < self.DAEMON_RADIO_TTL_SECONDS):
            return self._daemon_radio_state

        import urllib.error
        import urllib.request
        try:
            req = urllib.request.Request(
                self.DAEMON_RADIO_URL,
                headers={"Accept": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=2) as resp:
                body = json.loads(resp.read().decode("utf-8") or "{}")
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as e:
            logger.debug(f"daemon /radio unreachable: {e}")
            self._daemon_radio_state = None
            self._daemon_radio_state_at = now
            code = getattr(e, "code", None)   # HTTPError: the daemon did answer
            if code is not None or isinstance(e, ValueError):
                self._note_read("meshanchor_daemon")
            if code == 503:
                self._note_no_radio_open()
            elif code is not None:
                self._note_gap("meshcore_radio", f"the MeshAnchor service answered HTTP {code}")
            elif isinstance(e, ValueError):
                self._note_gap("meshcore_radio", "the answer could not be read")
            else:
                self._note_daemon_silent()
            return None
        self._note_read("meshanchor_daemon")
        radio = body.get("radio") if isinstance(body, dict) else None
        if not isinstance(radio, dict):
            self._note_gap("meshcore_radio", "the answer could not be read")
            return None
        self._daemon_radio_state = radio
        self._daemon_radio_state_at = now
        return radio

    def _collect_meshcore_self(self) -> Optional[Dict]:
        """Emit a synthetic feature for the local MeshCore radio.

        Fetches radio state from the daemon via ``GET /radio`` because the
        map service runs in a different process from meshanchor-daemon —
        ``get_active_handler()`` would return None here. Returns None when
        the daemon is unreachable, the pubkey is missing, or coords aren't
        valid. The pubkey is the stable feature id — without it dedup
        against discovered contacts can't work safely.
        """
        state = self._fetch_daemon_radio_state()
        if state is None:
            return None
        current = self._judge_radio(state)

        pubkey = (state.get("public_key") or "").lower()
        lat = state.get("radio_lat")
        lon = state.get("radio_lon")
        if not pubkey or not self._is_valid_coordinate(lat, lon):
            return None

        feature = self._make_feature(
            node_id=f"meshcore:{pubkey}",
            name=state.get("node_name") or f"MC-{pubkey[:8]}",
            lat=lat,
            lon=lon,
            network="meshcore",
            is_online=current,
            is_local=True,
            last_seen="now" if current else "",
            last_heard=state.get("last_refresh_ts"),
        )
        feature["properties"]["source"] = "meshcore_self"
        feature["properties"]["pubkey"] = pubkey
        feature["properties"]["model"] = state.get("model") or ""
        feature["properties"]["fw_build"] = state.get("fw_build") or ""
        return feature

    def _collect_mqtt(self) -> List[Dict]:
        """Collect nodes from MQTT subscriber if available.

        Tries the live subscriber singleton first (best data, includes sensors),
        then falls back to cached GeoJSON file. The daemon's own reader fills
        that file; whether IT still hears the broker is judged first.
        """
        self._judge_mqtt()
        # Try live subscriber first (has real-time sensor data)
        try:
            subscriber = get_local_subscriber()
            if subscriber.is_connected():
                geojson = subscriber.get_geojson()
                features = geojson.get("features", [])
                if features:
                    logger.debug(f"MQTT live: {len(features)} nodes with position")
                    return features
        except Exception as e:
            logger.debug(f"MQTT live collection error: {e}")

        # Fallback: cached MQTT node file
        try:
            mqtt_cache = self._cache_dir / "mqtt_nodes.json"
            if mqtt_cache.exists():
                age = time.time() - mqtt_cache.stat().st_mtime
                if not _future_mtime(mqtt_cache, age) \
                        and age < MQTT_CACHE_FRESH_S:
                    with open(mqtt_cache) as f:
                        data = json.load(f)
                    if data.get("type") == "FeatureCollection":
                        return data.get("features", [])
        except Exception as e:
            logger.debug(f"MQTT cache collection error: {e}")
            self._note_gap("mqtt", f"its node file could not be read ({type(e).__name__})")

        return []

    def _collect_node_tracker(self) -> List[Dict]:
        """Collect nodes from UnifiedNodeTracker cache files."""
        features = []

        # Check node_cache.json
        cache_path = get_real_user_home() / ".config" / "meshanchor" / "node_cache.json"

        if cache_path.exists():
            try:
                age = time.time() - cache_path.stat().st_mtime
                max_age = self.get_node_cache_max_age_seconds()
                if _future_mtime(cache_path, age):
                    pass   # clock artifact — not served, witnessed once
                elif age < max_age:  # Configurable, default 48 hours
                    with open(cache_path) as f:
                        data = json.load(f)

                    # Count nodes for logging
                    total_nodes = 0
                    if isinstance(data, list):
                        total_nodes = len(data)
                        for node in data:
                            feature = self._node_cache_to_feature(node)
                            if feature:
                                features.append(feature)
                    elif isinstance(data, dict) and "nodes" in data:
                        total_nodes = len(data["nodes"])
                        for node in data["nodes"]:
                            feature = self._node_cache_to_feature(node)
                            if feature:
                                features.append(feature)
                    elif isinstance(data, dict):
                        # Dict without "nodes" key - log for debugging
                        logger.debug(f"node_cache.json has dict format without 'nodes' key: {list(data.keys())}")

                    if features:
                        logger.debug(f"node_cache: {len(features)}/{total_nodes} nodes with position")
                else:
                    # Cache too old
                    age_hours = age / 3600
                    max_hours = max_age / 3600
                    logger.debug(f"node_cache.json too old: {age_hours:.1f}h > {max_hours:.1f}h max")
            except json.JSONDecodeError as e:
                logger.warning(f"node_cache.json JSON parse error: {e}")
            except PermissionError as e:
                logger.warning(f"node_cache.json permission denied: {e}")
            except Exception as e:
                logger.debug(f"Node cache read error: {e}")
        else:
            logger.debug(f"node_cache.json not found at: {cache_path}")

        # Check RNS nodes cache (operator-owned; shared path via the writer)
        from utils.paths import MeshAnchorPaths
        rns_cache = MeshAnchorPaths.rns_nodes_cache_path()
        if rns_cache.exists():
            rns_count = 0
            try:
                age = time.time() - rns_cache.stat().st_mtime
                max_age = self.get_rns_cache_max_age_seconds()
                if _future_mtime(rns_cache, age):
                    pass   # clock artifact — not served, witnessed once
                elif age < max_age:  # Configurable, default 1 hour
                    with open(rns_cache) as f:
                        data = json.load(f)

                    # Handle both list and dict-with-nodes format
                    nodes_list = []
                    if isinstance(data, list):
                        nodes_list = data
                    elif isinstance(data, dict) and "nodes" in data:
                        nodes_list = data["nodes"]

                    for node in nodes_list:
                        feature = self._rns_cache_to_feature(node)
                        if feature:
                            features.append(feature)
                            rns_count += 1

                    if rns_count:
                        logger.debug(f"rns_cache: {rns_count}/{len(nodes_list)} nodes with position")
                else:
                    age_mins = age / 60
                    max_mins = max_age / 60
                    logger.debug(f"RNS cache too old: {age_mins:.0f}m > {max_mins:.0f}m max")
            except Exception as e:
                logger.debug(f"RNS cache read error: {e}")

        return features

    def _collect_aredn(self) -> List[Dict]:
        """Collect nodes from AREDN mesh network.

        Scans the local AREDN network for nodes with GPS coordinates.
        AREDN nodes may have location data configured by the operator.
        """
        features = []

        # First try to connect to the local AREDN node
        local_node_ip = self._get_aredn_node_ip()
        if not local_node_ip:
            logger.debug("No AREDN node found on local network")
            configured = self._settings.get("aredn_node_ips", []) if self._settings else []
            if isinstance(configured, str):
                configured = [configured]
            wanted = [str(h) for h in configured or [] if h] or getattr(self, "_aredn_seen", [])
            if wanted:   # chosen by the operator, or read before: missed, not absent
                self._note_gap("aredn", f"node {', '.join(wanted)} did not answer")
            return []
        self._aredn_seen = [local_node_ip]

        try:
            # Get the local node info (may have location)
            client = AREDNClient(local_node_ip, timeout=5)
            local_node = client.get_node_info()

            if local_node is None:
                self._note_gap("aredn", f"node {local_node_ip} could not be read "
                                        f"({client.last_error or 'unknown error'})")
            else:
                self._note_read("aredn")
                unread = 0
                feature = self._aredn_node_to_feature(local_node)
                if feature:
                    features.append(feature)

                # Get neighbor nodes through links
                for link in local_node.links:
                    if link.ip:
                        try:
                            neighbor_client = AREDNClient(link.ip, timeout=3)
                            neighbor_node = neighbor_client.get_node_info()
                            if neighbor_node is None:
                                unread += 1
                            else:
                                neighbor_feature = self._aredn_node_to_feature(neighbor_node)
                                if neighbor_feature:
                                    # Add link quality info
                                    neighbor_feature["properties"]["link_type"] = link.link_type.value
                                    neighbor_feature["properties"]["link_quality"] = link.link_quality
                                    neighbor_feature["properties"]["snr"] = link.snr
                                    features.append(neighbor_feature)
                        except Exception as e:
                            unread += 1
                            logger.debug(f"Error fetching AREDN neighbor {link.ip}: {e}")
                gaps = [local_node.links_gap] if not local_node.links_complete else []
                if unread:
                    gaps.append(f"{unread} of {len(local_node.links)} neighbors did not answer")
                if gaps:
                    self._note_gap("aredn", ", ".join(gaps))

            if features:
                logger.debug(f"AREDN: {len(features)} nodes with position")

        except Exception as e:
            logger.debug(f"AREDN collection error: {e}")
            self._note_gap("aredn", f"collection failed ({type(e).__name__})")

        return features

    def _get_aredn_node_ip(self) -> Optional[str]:
        """Find AREDN node on local network.

        Checks user-configured IPs first, then common AREDN defaults.
        Configure via map_settings.json: "aredn_node_ips": ["10.54.25.1"]

        Validates with HTTP API response (not just socket test) to confirm
        the host is actually an AREDN node, not some other service on 8080.
        """
        import socket
        import urllib.request

        # User-configured AREDN node IPs (checked first)
        custom_ips = []
        if self._settings:
            custom_ips = self._settings.get("aredn_node_ips", [])
            if isinstance(custom_ips, str):
                custom_ips = [custom_ips]

        # Common AREDN addresses as fallback
        default_hosts = ['localnode.local.mesh', '10.0.0.1', '10.1.0.1', 'localnode']

        for host in custom_ips + default_hosts:
            try:
                # Quick socket pre-check (2s timeout) to avoid slow HTTP timeouts
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.settimeout(2)
                try:
                    result = sock.connect_ex((host, 8080))
                    if result != 0:
                        continue
                finally:
                    sock.close()

                # Validate with actual HTTP API response
                url = f"http://{host}:8080/a/sysinfo"
                req = urllib.request.Request(url, method='GET')
                req.add_header('User-Agent', 'MeshAnchor/1.0')
                with urllib.request.urlopen(req, timeout=3) as response:
                    data = response.read().decode('utf-8')
                    import json as _json
                    info = _json.loads(data)
                    # Verify it looks like an AREDN response
                    if isinstance(info, dict) and ('node' in info or 'sysinfo' in info
                                                    or 'meshrf' in info):
                        logger.debug(f"AREDN node confirmed at {host}")
                        return host
                    else:
                        logger.debug(f"Host {host}:8080 responds but not AREDN format")
            except Exception:
                continue
        return None

    def _aredn_node_to_feature(self, node) -> Optional[Dict]:
        """Convert AREDNNode to GeoJSON feature.

        Args:
            node: AREDNNode object from utils.aredn

        Returns:
            GeoJSON Feature dict or None if no valid location
        """
        # Check for valid location
        if not node.has_location():
            return None

        # Determine online status from scan time — AREDN uses longer threshold
        # If we just scanned it successfully, use current time as last_heard
        aredn_last_heard = time.time()
        is_online = self._is_node_online(aredn_last_heard, source="aredn")

        # Determine if this is a "gateway" type node
        # AREDN nodes with tunnels act as gateways
        try:
            is_gateway = int(node.tunnel_count) > 0
        except (TypeError, ValueError):
            is_gateway = False

        return self._make_feature(
            node_id=f"aredn_{node.hostname}",
            name=node.hostname,
            lat=node.latitude,
            lon=node.longitude,
            network="aredn",
            is_online=is_online,
            is_gateway=is_gateway,
            hardware=node.model,
            last_heard=aredn_last_heard,
            role=node.mesh_status or "AREDN",
            last_seen="online",
        )

    # RNS data collection methods (_collect_rns_direct, _load_rns_position_cache,
    # _load_nomadnet_peers, _rns_peer_to_feature, _node_cache_to_feature,
    # _rns_cache_to_feature) are inherited from RNSDataCollectorMixin
    # in _map_collector_rns.py

    def _make_feature(self, node_id: str, name: str, lat: float, lon: float,
                      network: str = "meshtastic", is_online: bool = False,
                      snr: Optional[float] = None, battery: Optional[int] = None,
                      hardware: str = "", role: str = "",
                      is_gateway: bool = False, via_mqtt: bool = False,
                      is_local: bool = False, last_seen: str = "",
                      last_heard: Optional[float] = None,
                      rssi: Optional[int] = None,
                      temperature: Optional[float] = None,
                      humidity: Optional[float] = None,
                      pressure: Optional[float] = None,
                      pm25: Optional[int] = None,
                      co2: Optional[int] = None,
                      iaq: Optional[int] = None,
                      channel_utilization: Optional[float] = None,
                      air_util_tx: Optional[float] = None,
                      channel_name: str = "",
                      has_encryption: Optional[bool] = None) -> Dict:
        """Create a GeoJSON Feature for a node.

        No non-finite float is stored (hfm #1, serving-seam slice; MeshForge
        187cb752): a NaN/±inf reading is UNKNOWN (None), a non-finite stamp
        reads unknown (last_heard 0, last_seen falls to its default label).
        ``utils.strict_json`` is the serve-side guarantee."""
        def _nf(v):
            return None if isinstance(v, float) and not math.isfinite(v) else v

        snr, rssi, battery = _nf(snr), _nf(rssi), _nf(battery)
        temperature, humidity, pressure = _nf(temperature), _nf(humidity), _nf(pressure)
        pm25, co2, iaq = _nf(pm25), _nf(co2), _nf(iaq)
        channel_utilization, air_util_tx = _nf(channel_utilization), _nf(air_util_tx)
        last_heard = _nf(last_heard)
        if isinstance(last_seen, float) and not math.isfinite(last_seen):
            last_seen = ""
        props = {
            "id": str(node_id),
            "name": name or str(node_id),
            "network": network,
            "is_online": is_online,
            "is_local": is_local,
            "is_gateway": is_gateway,
            "via_mqtt": via_mqtt,
            "snr": snr,
            "rssi": rssi,
            "battery": battery,
            "last_seen": last_seen or ("online" if is_online else "unknown"),
            "last_heard": last_heard or 0,
            "hardware": hardware,
            "role": role,
        }
        # Add sensor data only when present (avoid cluttering output)
        if temperature is not None:
            props["temperature"] = temperature
        if humidity is not None:
            props["humidity"] = humidity
        if pressure is not None:
            props["pressure"] = pressure
        if pm25 is not None:
            props["pm25"] = pm25
        if co2 is not None:
            props["co2"] = co2
        if iaq is not None:
            props["iaq"] = iaq
        if channel_utilization is not None:
            props["channel_utilization"] = channel_utilization
        if air_util_tx is not None:
            props["air_util_tx"] = air_util_tx
        # Channel/encryption info (Phase 3)
        if channel_name:
            props["channel_name"] = channel_name
        if has_encryption is not None:
            props["has_encryption"] = has_encryption
        return {
            "type": "Feature",
            "geometry": {
                "type": "Point",
                "coordinates": [lon, lat]
            },
            "properties": props,
        }

    def _place(self, features: Dict[str, Dict], f: Dict, replace: bool = False) -> None:
        """Add a source's feature. First source wins (``replace``: this one
        does), except a Meshtastic node's heard time: the freshest wins."""
        props = (f.get("properties") or {}) if isinstance(f, dict) else {}
        fid = props.get("id", "")
        if not fid:
            return
        held = features.get(fid)
        if held is None:
            features[fid] = f
        elif replace:
            self._merge_heard(props, held["properties"])
            features[fid] = f
        else:
            self._merge_heard(held["properties"], props)

    def _merge_feature(self, existing: Dict, new: Dict) -> None:
        """Merge new feature data into existing.

        - last_heard: the freshest valid one wins (_merge_heard); is_online is
          judged from it once every source is in (_rejudge_meshtastic).
        - For other properties: prefer non-null values (fill gaps).
        """
        new_props = new["properties"]
        ex_props = existing["properties"]

        self._merge_heard(ex_props, new_props)

        # Merge other properties (prefer non-null to fill gaps)
        for key, value in new_props.items():
            if key in ("is_online", "last_heard"):
                continue  # Already handled above
            if value is not None and value != "" and value != "unknown":
                existing_val = ex_props.get(key)
                if existing_val is None or existing_val == "" or existing_val == "unknown":
                    ex_props[key] = value

    def _load_cache(self) -> List[Dict]:
        """Last-known node state from disk (Source 7) — LastKnownCache.load."""
        return self._last_known.load()

    def _save_cache(self, geojson: Dict) -> None:
        """Throttled, atomic persist — LastKnownCache.save.

        MEASURED 2026-12-09 on meshanchor-server (/proc/<pid>/io): rewriting
        the 34 MB map_nodes.geojson every ~5 min collect was ~9.8 of the
        map service's 17.6 GB/day of SD writes."""
        self._last_known.save(geojson)

    def flush_cache(self) -> bool:
        """Write the latest snapshot now (service stop) — LastKnownCache.flush."""
        return self._last_known.flush()

    def get_cache_persist_stats(self) -> Dict[str, Any]:
        """Last-known-cache write cadence → /api/status.cache_persist.

        ``replays``: blind cycles that served the cache and (by design) did
        NOT re-save it — the witness for the H12 F4 gate in _collect_locked."""
        stats = dict(self._last_known.stats())
        stats["replays"] = getattr(self, "_cache_replays", 0)
        return stats

    def _get_source_summary(
        self, tcp: List, mqtt: List, tracker: List, aredn: List = None,
        direct_radio: List = None, rns_direct: List = None,
        unified_tracker: List = None, meshcore: List = None,
        meshforge_maps: List = None, meshcore_public: List = None,
    ) -> Dict:
        """Summarize which sources contributed data."""
        summary = {
            "meshcore": len(meshcore) if meshcore else 0,
            "unified_tracker": len(unified_tracker) if unified_tracker else 0,
            "meshtasticd": len(tcp),
            "direct_radio": len(direct_radio) if direct_radio else 0,
            "mqtt": len(mqtt),
            "node_tracker": len(tracker),
            "aredn": len(aredn) if aredn else 0,
            "rns_direct": len(rns_direct) if rns_direct else 0,
            "meshforge_maps": len(meshforge_maps) if meshforge_maps else 0,
            "meshcore_public": len(meshcore_public) if meshcore_public else 0,
        }
        # Surface meshtastic-disabled state so the map UI / API can
        # display "Meshtastic gateway disabled by profile" if needed.
        summary["meshtastic_enabled"] = self._meshtastic_enabled
        cap = getattr(self, "_meshcore_public_cap", None)
        if cap:
            summary["meshcore_public_capped"] = cap
        summary["meshforge_maps_enabled"] = self._meshforge_maps_enabled
        # Flag if HTTP was used (source tag on features)
        if tcp and any(f.get("properties", {}).get("source") == "meshtasticd_http" for f in tcp):
            summary["meshtasticd_via"] = "http"
        elif tcp:
            summary["meshtasticd_via"] = "tcp"
        return summary
