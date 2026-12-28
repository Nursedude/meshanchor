"""Sources that belong on the map and could not be read this collect.

A source that fails adds zero nodes, and so does a source with nothing to say.
Until 2026-12-22 a stopped shared map (meshforge-maps) was a debug line: its
nodes left the map and nothing said why. Each gap goes to the page in
``properties.source_gaps`` and to the journal once when it opens and closes.
"""
import logging
import math
from typing import Any, Dict, List

from utils._map_local_source_gaps import MapLocalSourceGapsMixin

logger = logging.getLogger(__name__)

SHARED_MAP_UNIT = "meshforge-maps"

#: What a person calls each source, for a map saved to a file.
#: The live page has its own words (sourceGapText in web/node_map.html).
_SOURCE_NAMES = {
    "meshforge_maps": "Shared map", "aredn": "AREDN", "meshanchor_daemon": "MeshAnchor service here",
    "meshcore_radio": "MeshCore radio here", "mqtt": "MQTT", "mqtt_nodes": "Saved MQTT nodes",
    "rns": "RNS here", "meshcore_public": "MeshCore public map", "meshtasticd": "Meshtastic radio here",
}


def unread_sources(properties: Any) -> List[str]:
    """What was missing when these nodes were collected, one plain line each.

    ``properties`` is the node collection's own report. [] = nothing was missing
    as far as it says; a collection without a report (a node file) says nothing.
    """
    gaps = properties.get("source_gaps") if isinstance(properties, dict) else None
    return [f"{_SOURCE_NAMES.get(gap['source'], gap['source'])}: {gap.get('reason') or 'not read'}"
            for gap in (gaps if isinstance(gaps, list) else [])
            if isinstance(gap, dict) and isinstance(gap.get("source"), str)]


class MapSourceGapsMixin(MapLocalSourceGapsMixin):

    def _reset_source_gaps(self) -> None:
        self._source_gaps: Dict[str, str] = {}
        self._sources_read = set()

    def _note_read(self, source: str) -> None:
        """It answered this collect: the only thing that may be called recovered."""
        if not hasattr(self, "_sources_read"):
            self._reset_source_gaps()
        self._sources_read.add(source)

    def _note_gap(self, source: str, reason: str) -> None:
        if not hasattr(self, "_source_gaps"):
            self._reset_source_gaps()
        self._source_gaps[source] = reason

    def _finish_source_gaps(self) -> List[Dict[str, str]]:
        now = dict(getattr(self, "_source_gaps", {}))
        before = getattr(self, "_open_gaps", {})
        for source in now.keys() - before.keys():
            logger.warning("Map source %s could not be read: %s", source, now[source])
        for source in before.keys() - now.keys():
            if source in getattr(self, "_sources_read", ()):
                logger.warning("Map source %s is read again", source)
            else:   # turned off or no longer configured: nothing was read
                logger.warning("Map source %s is no longer expected here; not read", source)
        self._open_gaps = now
        return [{"source": s, "reason": r} for s, r in sorted(now.items())]

    def _collect_meshforge_maps(self) -> List[Dict]:
        """The shared map's node list (:8808), our lowest-priority source.

        Endpoint from the operator's ``meshforge_maps`` settings. Never raises.
        [] with no gap noted = it answered with nothing, or this box has no
        shared map; [] with a gap = it should have answered and did not.
        """
        cfg = client = None
        try:
            from utils.meshforge_maps_config import load_maps_config
            cfg = load_maps_config()
            client = cfg.build_client()
            payload = client.fetch_nodes()
            if payload is not None:
                self._source_answered("meshforge_maps", SHARED_MAP_UNIT)
                rows = payload["features"]
                good = [f for f in rows if _usable(f)]
                if len(good) < len(rows):
                    self._note_gap("meshforge_maps",
                                   f"{len(rows) - len(good)} of {len(rows)} nodes could not be read")
                return good
            reason = client.last_error or "no answer"
        except Exception as e:
            logger.debug("meshforge-maps collection error: %s", e)
            reason = f"collection failed ({type(e).__name__})"
        if self._maps_is_expected(cfg):
            where = f" at {client.web_url}" if client else ""
            self._note_gap("meshforge_maps", f"{reason}{where}")
        return []

    def _maps_is_expected(self, cfg) -> bool:
        """Has this box a shared map to miss? The pull is on by default, so a
        box that never had one, or whose operator turned it off, says nothing."""
        from utils import meshforge_maps_lifecycle as life
        from utils.meshforge_maps_config import maps_endpoint_is_configured
        chosen = bool(cfg is None or maps_endpoint_is_configured()
                      or self._was_read("meshforge_maps"))
        if cfg is None or not life.is_localhost(cfg.host):
            return True
        return self._unit_expected(SHARED_MAP_UNIT, otherwise=chosen)


def _usable(feature) -> bool:
    """One malformed row from another program must not fail our collect or the
    page, which reads geometry.coordinates of every node. The shared map sends
    only points with an id."""
    if not isinstance(feature, dict):
        return False
    props, geom = feature.get("properties"), feature.get("geometry")
    at = geom.get("coordinates") if isinstance(geom, dict) else None
    return (isinstance(props, dict) and isinstance(props.get("id"), (str, int))
            and isinstance(at, list) and len(at) >= 2
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
                    for v in at[:2]))
