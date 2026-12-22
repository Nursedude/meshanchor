"""Configuration accessors + node-validity predicates for the map data collector.

Extracted from map_data_collector.py 2026-07-14 for MF025 size compliance (the MA
twin of MeshForge's MapCollectorConfigMixin split). Pure code motion — no behavior
change. These methods only touch ``self._settings``, the ``self.DEFAULT_*`` class
attributes (defined on MapDataCollector), and stdlib; they carry NO hub-global
dependencies, so no ``_hub()`` indirection is needed.

Expects on the host class (MapDataCollector): ``self._settings`` (a
SettingsManager or None) and the ``DEFAULT_*`` threshold/host/port class
attributes.
"""
import logging
import math
import time
from typing import Optional

from utils.finite_stamp import finite

logger = logging.getLogger(__name__)

# (key, repr(value)) already warned about: once per bad value, not per call.
_WARNED_BAD_THRESHOLD: set = set()
MIN_THRESHOLD_MINUTES = 1 / 60           # below: int(minutes * 60) is a 0 s window
MAX_THRESHOLD_MINUTES = 365 * 24 * 60    # above: not a window


def _usable_minutes(key: str, minutes, default):
    """``minutes`` if it is a sane number, else ``default``, said once in the
    journal (hfm #3; port of MeshForge's). The Meshtastic judge runs outside the
    per-source try blocks, so a typo here ("2h") would otherwise end the collect."""
    number = finite(minutes)
    if number is not None and MIN_THRESHOLD_MINUTES <= number <= MAX_THRESHOLD_MINUTES:
        return minutes
    mark = (key, repr(minutes)[:80])
    if mark not in _WARNED_BAD_THRESHOLD:
        _WARNED_BAD_THRESHOLD.add(mark)
        logger.warning("map_settings %s=%s is not a number of minutes in [1/60, %d]; "
                       "using the default %s min", key, mark[1], MAX_THRESHOLD_MINUTES, default)
    return default


def _age_label(heard) -> str:
    if not heard:
        return "unknown"
    age = max(0, int(time.time() - heard))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if age >= size:
            return f"{age // size}{unit} ago"
    return f"{age}s ago"


# A last_heard more than this many seconds in the FUTURE is implausible (upstream
# clock skew / a hostile injected stamp) and must not read as "online". Consumed
# by _is_node_online.
_ONLINE_FUTURE_SKEW_TOLERANCE_S = 300


class MapCollectorConfigMixin:
    """Settings/threshold accessors + coordinate/timestamp validity predicates
    for MapDataCollector (see module docstring for the host-class contract)."""

    @staticmethod
    def _is_valid_coordinate(lat, lon) -> bool:
        """Validate geographic coordinates.

        Rejects:
        - None values
        - NaN or Infinity
        - Out-of-range (lat must be -90..90, lon must be -180..180)
        - Default zero (both lat AND lon are exactly 0 — unset GPS)

        Accepts:
        - Nodes near the equator/prime meridian where only ONE coord is near zero
        - Any valid coordinate pair within range
        """
        if lat is None or lon is None:
            return False
        try:
            lat = float(lat)
            lon = float(lon)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(lat) or not math.isfinite(lon):
            return False
        if lat < -90 or lat > 90 or lon < -180 or lon > 180:
            return False
        # Reject default-zero GPS (both exactly 0.0 = unset), but allow
        # nodes where only one axis is near zero (legitimate equator/meridian)
        if lat == 0.0 and lon == 0.0:
            return False
        return True

    def get_node_cache_max_age_seconds(self) -> int:
        """Get max age for node_cache.json in seconds."""
        if self._settings:
            hours = self._settings.get("node_cache_max_age_hours", self.DEFAULT_NODE_CACHE_MAX_AGE_HOURS)
        else:
            hours = self.DEFAULT_NODE_CACHE_MAX_AGE_HOURS
        return int(hours * 3600)

    def get_rns_cache_max_age_seconds(self) -> int:
        """Get max age for RNS temp cache in seconds."""
        if self._settings:
            hours = self._settings.get("rns_cache_max_age_hours", self.DEFAULT_RNS_CACHE_MAX_AGE_HOURS)
        else:
            hours = self.DEFAULT_RNS_CACHE_MAX_AGE_HOURS
        return int(hours * 3600)

    def set_node_cache_max_age_hours(self, hours: int) -> None:
        """Set max age for node_cache.json in hours."""
        if self._settings:
            self._settings.set("node_cache_max_age_hours", hours)
            self._settings.save()
            logger.info(f"Node cache max age set to {hours} hours")

    def set_rns_cache_max_age_hours(self, hours: int) -> None:
        """Set max age for RNS temp cache in hours."""
        if self._settings:
            self._settings.set("rns_cache_max_age_hours", hours)
            self._settings.save()
            logger.info(f"RNS cache max age set to {hours} hours")

    def get_online_threshold_seconds(self) -> int:
        """The global window, for a source with no window of its own (e.g.
        MeshCore). Default: 15 minutes. Meshtastic does NOT use it: see
        get_source_threshold_seconds("meshtastic").
        """
        key, default = "online_status_threshold_minutes", self.DEFAULT_ONLINE_THRESHOLD_MINUTES
        settings = getattr(self, "_settings", None)
        minutes = settings.get(key, default) if settings else default
        return int(_usable_minutes(key, minutes, default) * 60)

    def set_online_threshold_minutes(self, minutes: int) -> None:
        """Set online status threshold in minutes.

        Args:
            minutes: Consider nodes online if heard within this many minutes.
                    Use higher values for networks with longer update intervals.
        """
        if self._settings:
            self._settings.set("online_status_threshold_minutes", minutes)
            self._settings.save()
            logger.info(f"Online status threshold set to {minutes} minutes")

    def get_source_threshold_seconds(self, source: str) -> int:
        """Get online threshold for a specific network source.

        Per-source thresholds allow different timeout windows per network type:
        - meshtastic: 120 min (firmware's own online window)
        - mqtt: 15 min (no map consumer: an MQTT marker IS a Meshtastic node)
        - rns: 30 min (announces less frequently)
        - aredn: 60 min (scans are infrequent)

        A source not listed uses DEFAULT_ONLINE_THRESHOLD_MINUTES.

        Args:
            source: Network source type ("meshtastic", "mqtt", "rns", "aredn")

        Returns:
            Threshold in seconds
        """
        key = f"{source}_threshold_minutes"
        defaults = {
            "meshtastic": self.DEFAULT_MESHTASTIC_THRESHOLD_MINUTES,
            "mqtt": self.DEFAULT_MQTT_THRESHOLD_MINUTES,
            "rns": self.DEFAULT_RNS_THRESHOLD_MINUTES,
            "aredn": self.DEFAULT_AREDN_THRESHOLD_MINUTES,
        }
        default = defaults.get(source, self.DEFAULT_ONLINE_THRESHOLD_MINUTES)
        settings = getattr(self, "_settings", None)
        minutes = settings.get(key, default) if settings else default
        return int(_usable_minutes(key, minutes, default) * 60)

    @staticmethod
    def _is_meshtastic(props) -> bool:
        return isinstance(props, dict) and props.get("network") == "meshtastic"

    def _heard_epoch(self, stamp) -> float:
        """``stamp`` as an epoch a node can have been heard at, else 0.0 (not a
        time, or in the future; milliseconds land there too)."""
        heard = self._coerce_epoch(stamp)
        return heard if 0 < heard <= time.time() + _ONLINE_FUTURE_SKEW_TOLERANCE_S else 0.0

    def _merge_heard(self, held, other) -> None:
        """Two sources know one Meshtastic node: ``held`` keeps the freshest
        valid heard time. Other networks keep first-source-wins."""
        if self._is_meshtastic(held) and self._is_meshtastic(other):
            heard = self._heard_epoch(other.get("last_heard"))
            if heard > self._heard_epoch(held.get("last_heard")):
                held["last_heard"] = heard

    def _judge_meshtastic(self, props) -> Optional[bool]:
        """THE map's verdict on a Meshtastic node: heard within the 2 h window?
        None = no verdict (another network, or no heard time of its own).

        Reads ``last_heard`` only; ``last_seen`` is a label, and in the
        gateway's records a merge stamp. The epoch judged is left in
        ``last_heard`` (an impossible one is removed), so the page, the age
        filter and the replay cache read the same time."""
        if not self._is_meshtastic(props) or not props.get("last_heard"):
            return None
        heard = self._heard_epoch(props["last_heard"])
        if not heard:
            del props["last_heard"]
            return False
        props["last_heard"] = heard
        return self._is_node_online(heard, source="meshtastic")

    def _rejudge_meshtastic(self, nodes) -> None:
        """The one seam: each source judged ``is_online`` by its own window (or
        not at all); re-judge every Meshtastic node by the map's. No heard time
        is never online: a cache or a claim is not evidence. ``last_seen`` is
        rewritten from the same time, so the page cannot say "0s ago" beside
        "Not heard in 2 h"."""
        for props in nodes:
            if self._is_meshtastic(props):
                props["is_online"] = bool(self._judge_meshtastic(props))
                props["last_seen"] = _age_label(props.get("last_heard"))

    @staticmethod
    def _coerce_epoch(v) -> float:
        """Best-effort convert a timestamp to a Unix-epoch float.

        Accepts int/float, a numeric string, or an ISO-8601 string; returns 0.0
        (== "unknown") for anything unparseable, and NEVER raises. A source cache
        can carry a timestamp as an ISO string; passing that into a `<= 0`
        comparison raises TypeError, which a collector's `except` turns into a
        DROPPED node — worse than rendering it offline. (QA audit 2026-07-06.)

        The number rule is ``utils.finite_stamp.finite`` — THE one rule, not a
        copy (MeshForge port 2026-12-18): this copy raised OverflowError on a
        400-digit int (breaking NEVER-raises) and passed NaN / ±inf (and the
        strings "nan", "inf", "1e999") through, which ``json.dumps`` serves as
        ``NaN``/``Infinity`` — not JSON; a browser rejects the WHOLE payload.
        Parsing a string is this function's job; judging the number is
        finite()'s."""
        if isinstance(v, str):
            s = v.strip()
            if not s:
                return 0.0
            try:
                v = float(s)
            except ValueError:
                try:
                    from datetime import datetime
                    v = datetime.fromisoformat(
                        s.replace("Z", "+00:00")).timestamp()
                except (ValueError, OverflowError, OSError):
                    return 0.0
        f = finite(v)
        return 0.0 if f is None else f

    def _is_node_online(self, last_heard, source: str = "meshtastic") -> bool:
        """Determine if a node is online based on last_heard timestamp.

        Single source of truth for online status determination.
        Uses per-source thresholds for accurate status across network types.

        Args:
            last_heard: Unix timestamp (0/None/unparseable = unknown). Coerced
                defensively — a non-numeric value must never raise out of the SSOT.
            source: Network source type for threshold lookup

        Returns:
            True if the node was heard within the source's threshold window
        """
        last_heard = self._coerce_epoch(last_heard)
        if not last_heard or last_heard <= 0:
            return False
        age = time.time() - last_heard
        # A forgeable/hostile FUTURE timestamp (clock skew or an injected "last
        # seen 2099") makes age negative → online forever. Reject anything
        # meaningfully in the future; a small negative (benign skew) still counts
        # as fresh. (QA audit 2026-07-06.)
        if age < -_ONLINE_FUTURE_SKEW_TOLERANCE_S:
            return False
        threshold = self.get_source_threshold_seconds(source)
        return age < threshold

    def get_meshtasticd_host(self) -> str:
        """Get meshtasticd host setting."""
        if self._settings:
            return self._settings.get("meshtasticd_host", self.DEFAULT_MESHTASTICD_HOST)
        return self.DEFAULT_MESHTASTICD_HOST

    def get_meshtasticd_port(self) -> int:
        """Get meshtasticd port setting."""
        if self._settings:
            return int(self._settings.get("meshtasticd_port", self.DEFAULT_MESHTASTICD_PORT))
        return self.DEFAULT_MESHTASTICD_PORT

    def get_meshtasticd_tcp_collect_timeout_seconds(self) -> float:
        """Wall-clock cap for the meshtasticd TCP collect (connect + nodedb sync).

        Bounds how long a wedged daemon can hold ``_collect_lock``. See
        ``DEFAULT_MESHTASTICD_TCP_COLLECT_TIMEOUT_SECONDS`` for the why.
        """
        if self._settings:
            return float(self._settings.get(
                "meshtasticd_tcp_collect_timeout_seconds",
                self.DEFAULT_MESHTASTICD_TCP_COLLECT_TIMEOUT_SECONDS,
            ))
        return float(self.DEFAULT_MESHTASTICD_TCP_COLLECT_TIMEOUT_SECONDS)

    def set_meshtasticd_connection(self, host: str, port: int) -> bool:
        """Set meshtasticd connection. True iff persisted; False on missing
        settings backend (no-op) or failed save (#74 caller-honesty)."""
        if not self._settings:
            logger.warning("set_meshtasticd_connection(%s:%s): no settings backend; not persisted", host, port)
            return False
        self._settings.set("meshtasticd_host", host)
        self._settings.set("meshtasticd_port", port)
        ok = self._settings.save()
        if ok:
            logger.info(f"Meshtasticd connection set to {host}:{port}")
        return ok

