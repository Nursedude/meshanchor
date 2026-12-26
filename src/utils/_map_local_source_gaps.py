"""Which of this box's own services the map should miss when they do not answer.

Drilled 2026-12-26: meshanchor-daemon and the MQTT broker each stopped, and the
open map said nothing. A failed read of a source that BELONGS here is a gap
(``_map_source_gaps``); a box that never had it, or whose operator turned the
unit off, stays silent. The map never talks to the broker itself: the daemon
does, and says so in ``daemon_status.json``.
"""
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from utils.paths import get_real_user_home

logger = logging.getLogger(__name__)

UNIT_RECHECK_S = 600   # systemd is asked only while a source is not answering
DAEMON_UNIT = "meshanchor-daemon"


class MapLocalSourceGapsMixin:

    # --- does it belong here? -------------------------------------------------

    def _unit_status(self, unit: str):
        """systemd's word on ``unit``, asked again at most every 10 minutes."""
        from utils import meshforge_maps_lifecycle as life
        asked = self.__dict__.setdefault("_units_asked", {})
        at, status = asked.get(unit, (None, None))
        if at is None or time.monotonic() - at > UNIT_RECHECK_S:
            status = life.get_unit_status(unit)
            asked[unit] = (time.monotonic(), status)
        return status

    def _unit_expected(self, unit: str, otherwise: bool = False) -> bool:
        """Installed and not turned off. With no unit (or systemd not
        answering) ``otherwise`` decides."""
        status = self._unit_status(unit)
        if status.installed:
            return not (status.enabled is False and status.active is False)
        if status.error:
            logger.debug("%s: cannot tell if it is installed: %s", unit, status.error)
        return otherwise

    def _source_answered(self, source: str, unit: Optional[str] = None) -> None:
        """Read this collect. Remembered, so it is missed when it stops even
        with no unit; the next failure asks systemd afresh."""
        self.__dict__.setdefault("_ever_read", set()).add(source)
        self.__dict__.setdefault("_units_asked", {}).pop(unit, None)
        self._note_read(source)

    def _was_read(self, source: str) -> bool:
        return source in self.__dict__.get("_ever_read", ())

    # --- the daemon and its radio ----------------------------------------------

    def _daemon_expected(self) -> bool:
        return self._unit_expected(DAEMON_UNIT, otherwise=self._was_read("meshcore_radio"))

    def _daemon_status(self) -> Tuple[Dict[str, Any], str]:
        """(services, fault). fault "" = written just now by a running daemon.
        ({}, "") = there is no status file, so no daemon ever ran here."""
        from gateway.meshcore_observer_status import daemon_faults, default_stale_after_s
        path = get_real_user_home() / ".config" / "meshanchor" / "daemon_status.json"
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}, ""
        except (OSError, ValueError) as e:
            return {}, f"daemon status could not be read ({type(e).__name__})"
        if not isinstance(doc, dict) or not isinstance(doc.get("services"), dict):
            return {}, "daemon status is not understood"
        faults, _age, _status = daemon_faults(
            doc, now=datetime.now(timezone.utc), stale_after_s=default_stale_after_s())
        return doc["services"], "; ".join(faults)

    def _bridge_radio_state(self) -> Tuple[Optional[str], str]:
        """The bridge's word on the MeshCore radio, and why it may be old."""
        services, fault = self._daemon_status()
        at: Any = services
        for key in ("gateway_bridge", "health", "subsystems", "meshcore"):
            at = at.get(key) if isinstance(at, dict) else None
        return (at if isinstance(at, str) else None), fault

    def _note_daemon_silent(self) -> None:
        if self._daemon_expected():
            self._note_gap("meshanchor_daemon", "it did not answer")

    def _note_bad_radio_answer(self, reason: str) -> None:
        """Not a radio state. Where no daemon belongs it is another program on
        that port (HamClock uses 8081 too), and none of our business."""
        if self._daemon_expected():
            self._note_read("meshanchor_daemon")
            self._note_gap("meshcore_radio", reason)

    def _note_no_radio_open(self) -> None:
        """503: no radio is open. A fault only where a daemon and a radio belong."""
        if not self._daemon_expected():
            return
        self._note_read("meshanchor_daemon")
        state, _fault = self._bridge_radio_state()
        if self._was_read("meshcore_radio") or state not in (None, "disabled"):
            self._note_gap("meshcore_radio", "the MeshAnchor service has no radio open")

    def _judge_radio(self, radio: Dict[str, Any]) -> bool:
        """True = these values are the radio's now. /radio keeps serving the
        last ones it read, so it alone cannot say the radio is still there."""
        state, fault = self._bridge_radio_state()
        connected = state in ("healthy", "degraded") and not fault
        if not radio.get("source"):
            reason = str(radio.get("error") or "it has not been read yet")
        elif radio.get("error") and not connected:
            # /radio keeps an error until its next refresh; a bridge that is
            # connected now outranks it
            reason = str(radio["error"])
        elif state == "disconnected" and not fault:
            reason = "disconnected"
        else:
            self._source_answered("meshcore_radio", DAEMON_UNIT)
            return True
        self._note_gap("meshcore_radio", reason)
        return False

    # --- MQTT ------------------------------------------------------------------

    def _judge_mqtt(self) -> None:
        """Is the daemon's broker reader connected? No reader here = silence."""
        services, fault = self._daemon_status()
        reader = services.get("mqtt_subscriber")
        if fault:
            if (reader is not None or not services) and self._daemon_expected():
                self._note_gap("mqtt", f"its reader is not running: {fault}")
            return
        if reader is None:
            return
        stats = reader.get("stats") if isinstance(reader, dict) else None
        connected = stats.get("connected") if isinstance(stats, dict) else None
        if connected is True:
            self._source_answered("mqtt")
        elif connected is False:
            self._note_gap("mqtt", "not connected to the broker")
        else:
            self._note_gap("mqtt", "unknown: restart the MeshAnchor service, it does not report its broker link")

    # --- RNS ---------------------------------------------------------------------

    def _note_rns_gap(self, reason: str, running: bool = False) -> None:
        """``running``: rnsd is up here, so it belongs here."""
        users_own = (get_real_user_home() / ".config" / "systemd" / "user"
                     / "default.target.wants" / "rnsd.service")
        if running or users_own.exists() or self._unit_expected(
                "rnsd", otherwise=self._was_read("rns")):
            self._note_gap("rns", reason)

    # --- meshtasticd ---------------------------------------------------------------

    def _note_meshtasticd_gap(self, reason: str, running: bool = False) -> None:
        from utils.meshforge_maps_lifecycle import is_localhost
        if running or not is_localhost(self.get_meshtasticd_host()) or self._unit_expected(
                "meshtasticd", otherwise=self._was_read("meshtasticd")):
            self._note_gap("meshtasticd", reason)


__all__: List[str] = ["MapLocalSourceGapsMixin", "UNIT_RECHECK_S"]
