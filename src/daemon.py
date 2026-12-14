#!/usr/bin/env python3
"""
MeshAnchor Daemon — Headless NOC Service Manager

Runs MeshAnchor core services without TUI dependency.
Designed for long-running unattended operation (days/weeks).

Usage:
    python3 src/daemon.py start [--profile <name>] [--foreground]
    python3 src/daemon.py stop
    python3 src/daemon.py status [--json]
    python3 src/daemon.py restart
    python3 src/daemon.py reload

Via systemd:
    systemctl start meshanchor-daemon
    systemctl status meshanchor-daemon

Services managed (each toggleable via daemon.yaml):
    - Gateway bridge (RNS <-> Meshtastic)
    - Health monitoring (ActiveHealthProbe)
    - MQTT subscriber (nodeless monitoring)
    - Config API server (REST on localhost)
    - Map server (coverage HTTP server)
    - Telemetry poller (silent node detection)
    - Node tracker (discovery and monitoring)
"""

import json
import logging
import os
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Callable, Dict, List, Optional

# Ensure src/ is in path
_src_dir = Path(__file__).parent
if str(_src_dir) not in sys.path:
    sys.path.insert(0, str(_src_dir))

from __version__ import __version__
from daemon_config import DaemonConfig
from utils.event_bus import event_bus
from utils.paths import get_real_user_home
from utils.safe_import import safe_import

# Optional imports — daemon degrades gracefully if modules missing
load_or_detect_profile, get_profile_by_name, _HAS_PROFILES = safe_import(
    'utils.deployment_profiles', 'load_or_detect_profile', 'get_profile_by_name'
)

logger = logging.getLogger("meshanchord")


# =============================================================================
# DaemonService Protocol
# =============================================================================

class DaemonService:
    """Base class for services managed by the daemon.

    Subclasses must implement start(), stop(), is_alive(), get_status().
    """

    name: str = "unnamed"

    def start(self) -> bool:
        """Start the service. Returns True on success."""
        raise NotImplementedError

    def stop(self, timeout: float = 5.0) -> None:
        """Stop the service gracefully."""
        raise NotImplementedError

    def is_alive(self) -> bool:
        """Check if the service is still running."""
        raise NotImplementedError

    def get_status(self) -> dict:
        """Get service status for reporting."""
        return {"name": self.name, "alive": self.is_alive()}


# =============================================================================
# Service Wrappers
# =============================================================================

class GatewayBridgeService(DaemonService):
    """Wraps gateway_cli.py headless bridge API."""

    name = "gateway_bridge"

    def start(self) -> bool:
        try:
            from gateway.gateway_cli import start_gateway_headless
            from gateway.config import GatewayConfig
            from utils.service_check import check_service

            # GatewayConfig.enabled defaults to False — that's correct
            # for the TUI flow (operator opts in by saving the config).
            # For the headless daemon, derive intent from runtime state:
            # if meshtasticd is actually running on this host, enable
            # Meshtastic bridging. This preserves MeshCore-only deploys
            # (no meshtasticd → enabled stays False → no mesh thread)
            # while fixing the deploy-default-disconnected silent failure
            # diagnosed on VolcanoAI 2026-05-05 (drift #5: bridge thread
            # never started because no gateway.json existed and the
            # dataclass default disabled it).
            config = GatewayConfig.load()
            if not config.enabled:
                meshtasticd_status = check_service('meshtasticd')
                if meshtasticd_status.available:
                    logger.info(
                        "gateway_bridge: meshtasticd detected, enabling "
                        "Meshtastic bridging (config default was False)"
                    )
                    config.enabled = True
            return start_gateway_headless(config=config)
        except Exception as e:
            logger.error(f"Gateway start failed: {e}")
            return False

    def stop(self, timeout: float = 5.0) -> None:
        try:
            from gateway.gateway_cli import stop_gateway_headless
            stop_gateway_headless()
        except Exception as e:
            logger.error(f"Gateway stop error: {e}")

    def is_alive(self) -> bool:
        try:
            from gateway.gateway_cli import is_gateway_running
            return is_gateway_running()
        except Exception:
            return False

    def get_status(self) -> dict:
        try:
            from gateway.gateway_cli import get_gateway_stats
            stats = get_gateway_stats()
            stats["name"] = self.name
            # ThreadWatchdog reads `status.get("alive", False)` — gateway_cli's
            # dict uses `running`, not `alive`. Without normalizing, every
            # watchdog cycle saw the bridge as dead and respawned it on the
            # 60s interval (observed on meshanchor-server 2026-05-02). Other
            # service shims set this directly; the gateway shim borrows
            # gateway_cli's stats dict and must translate.
            stats["alive"] = self.is_alive()
            return stats
        except Exception:
            return {"name": self.name, "alive": False, "status": "error"}


class HealthProbeService(DaemonService):
    """Wraps ActiveHealthProbe singleton."""

    name = "health_probe"

    def __init__(self, interval: int = 30):
        self._interval = interval
        self._probe = None

    def start(self) -> bool:
        try:
            from utils.active_health_probe import get_health_probe
            self._probe = get_health_probe(interval=self._interval)
            self._probe.start()
            return True
        except Exception as e:
            logger.error(f"Health probe start failed: {e}")
            return False

    def stop(self, timeout: float = 5.0) -> None:
        if self._probe:
            self._probe.stop(timeout=timeout)

    def is_alive(self) -> bool:
        if not self._probe or not self._probe._thread:
            return False
        return self._probe._thread.is_alive()

    def get_status(self) -> dict:
        if not self._probe:
            return {"name": self.name, "alive": False}
        return {
            "name": self.name,
            "alive": self.is_alive(),
            "checks": self._probe.get_all_status(),
        }


class MQTTSubscriberService(DaemonService):
    """Wraps MQTTNodelessSubscriber for packet monitoring."""

    name = "mqtt_subscriber"

    def __init__(self, broker: str = "localhost", port: int = 1883):
        self._broker = broker
        self._port = port
        self._subscriber = None

    def start(self) -> bool:
        try:
            from monitoring.mqtt_subscriber import MQTTNodelessSubscriber
            # MQTTNodelessSubscriber accepts only `config: dict`; instantiate
            # with file/default config, then overlay daemon broker/port so the
            # service shim can target a non-default broker without dropping
            # channel/topic settings from the loaded config.
            self._subscriber = MQTTNodelessSubscriber()
            # MQTT-CFG S5: an unreadable saved file is refused by the
            # subscriber (never silently the defaults) — report it as a failed
            # start, not "started". Other start() results keep the old
            # contract: the subscriber reconnects on its own.
            config_error = getattr(self._subscriber, "config_error", None)
            if config_error:
                logger.error("MQTT subscriber not started — saved settings "
                             "unreadable: %s", config_error)
                return False
            self._subscriber._config['broker'] = self._broker
            self._subscriber._config['port'] = self._port
            # Localhost mosquitto is plain MQTT by default; use_tls defaults
            # to True (correct for the public broker on :8883). Without this
            # override the daemon attempts a TLS handshake on :1883,
            # mosquitto logs 'protocol error', paho-mqtt waits for CONNACK
            # that never comes, and we hit the 10s connect_timeout.
            # Diagnosed on VolcanoAI 2026-05-05 via strace + mosquitto.log.
            if self._broker in ('localhost', '127.0.0.1', '::1'):
                self._subscriber._config['use_tls'] = False
            self._subscriber.start()
            return True
        except Exception as e:
            logger.error(f"MQTT subscriber start failed: {e}")
            return False

    def stop(self, timeout: float = 5.0) -> None:
        if self._subscriber:
            try:
                self._subscriber.stop()
            except Exception as e:
                logger.error(f"MQTT subscriber stop error: {e}")

    def is_alive(self) -> bool:
        # The subscriber has internal reconnect logic (auto_reconnect +
        # exp. backoff), so transient connection failures (e.g. mosquitto
        # not yet ready at daemon boot) shouldn't count as dead — that
        # restart-looped on meshanchor-server 2026-05-02 because the
        # previous check used `_running`, which doesn't exist on this
        # class, so getattr defaulted to False every cycle. The right
        # liveness signal is whether `stop()` was called: as long as
        # _stop_event isn't set, the subscriber is owning its retries.
        if not self._subscriber:
            return False
        stop_event = getattr(self._subscriber, '_stop_event', None)
        if stop_event is None:
            return False
        return not stop_event.is_set()

    def get_status(self) -> dict:
        status = {"name": self.name, "alive": self.is_alive()}
        if self._subscriber and hasattr(self._subscriber, 'get_stats'):
            status["stats"] = self._subscriber.get_stats()
        return status


class ConfigAPIService(DaemonService):
    """Wraps ConfigAPIServer HTTP server."""

    name = "config_api"

    def __init__(self, port: int = 8081):
        self._port = port
        self._server = None

    def start(self) -> bool:
        try:
            from utils import config_api as config_api_mod
            if hasattr(config_api_mod, 'create_gateway_config_api'):
                api = config_api_mod.create_gateway_config_api()
            else:
                from utils.config_api import ConfigurationAPI
                from utils.common import SettingsManager
                settings = SettingsManager("gateway")
                api = ConfigurationAPI(settings)

            from utils.config_api import ConfigAPIServer
            self._server = ConfigAPIServer(
                api, host="127.0.0.1", port=self._port
            )
            self._server.start()
            return True
        except Exception as e:
            logger.error(f"Config API start failed: {e}")
            return False

    def stop(self, timeout: float = 5.0) -> None:
        if self._server:
            try:
                self._server.stop()
            except Exception as e:
                logger.error(f"Config API stop error: {e}")

    def is_alive(self) -> bool:
        if not self._server:
            return False
        return getattr(self._server, '_running', False)

    def get_status(self) -> dict:
        return {
            "name": self.name,
            "alive": self.is_alive(),
            "port": self._port,
        }


class TelemetryPollerService(DaemonService):
    """Wraps TelemetryPoller for silent node polling."""

    name = "telemetry_poller"

    def __init__(self, poll_interval_minutes: int = 30):
        self._interval = poll_interval_minutes
        self._poller = None

    def start(self) -> bool:
        try:
            from utils.telemetry_poller import TelemetryPoller
            self._poller = TelemetryPoller(
                poll_interval_minutes=self._interval
            )
            self._poller.start()
            return True
        except Exception as e:
            logger.error(f"Telemetry poller start failed: {e}")
            return False

    def stop(self, timeout: float = 5.0) -> None:
        if self._poller:
            try:
                self._poller.stop()
            except Exception as e:
                logger.error(f"Telemetry poller stop error: {e}")

    def is_alive(self) -> bool:
        if not self._poller:
            return False
        thread = getattr(self._poller, '_thread', None)
        return thread is not None and thread.is_alive()

    def get_status(self) -> dict:
        return {"name": self.name, "alive": self.is_alive()}


class NodeTrackerService(DaemonService):
    """Wraps UnifiedNodeTracker singleton + periodic NodeHistoryDB flush.

    The map service runs in a separate process (meshanchor-map.service)
    and reads node_history.db to populate /api/status. Without this
    flush, the daemon's tracker observations stay in-process and never
    reach the map — its tracker singleton is a different instance and
    its own collect cycle pulls from a different in-memory view.
    Writing tracker state to the shared SQLite DB (WAL mode, concurrent-
    safe) lets the map process pick it up on the next /api/status read.
    """

    name = "node_tracker"
    HISTORY_FLUSH_INTERVAL = 30  # seconds — matches map collector cadence

    def __init__(self):
        self._tracker = None
        self._history = None
        self._writer_thread = None
        self._stop_event = threading.Event()
        self._last_flush_count = 0

    def start(self) -> bool:
        try:
            from gateway.node_tracker import get_node_tracker
            self._tracker = get_node_tracker()
        except Exception as e:
            logger.error(f"Node tracker start failed: {e}")
            return False

        # Arm retention on the SINGLETON as well as on the bridge's own
        # tracker. This daemon runs two UnifiedNodeTracker instances — the one
        # above and RNSMeshtasticBridge's — and BOTH write the same two cache
        # files (honest_failure_modes #8, two writers of one artifact). The
        # bridge's writes periodically; this one writes only in stop(), and
        # because services stop in reverse registration order it writes LAST.
        # An un-armed singleton would therefore hand back the full
        # announce-space population it loaded at startup, silently undoing the
        # bridge's TTL sweep on every clean shutdown. Same pins, both objects.
        try:
            from gateway.config import GatewayConfig
            self._tracker.set_retention_pins(
                GatewayConfig.load().rns.get_retention_pins())
        except Exception as e:
            # Inert retention keeps the old keep-everything behaviour, which
            # is survivable; evicting with a half-built pin set is not.
            logger.warning(f"Node retention left inert on the singleton — "
                           f"could not derive pins: {e}")

        self._stop_event.clear()
        try:
            from utils.node_history import NodeHistoryDB
            # WAL anchor (MF 372ad124 seam): the daemon is a long-lived
            # node_history writer too (Fable MA seam r1 F2) — covers the
            # map-down window; the map's own hold covers the rest.
            self._history = NodeHistoryDB(hold_anchor=True)
            self._writer_thread = threading.Thread(
                target=self._flush_loop,
                daemon=True,
                name="node-history-writer",
            )
            self._writer_thread.start()
        except Exception as e:
            # Non-fatal: tracker stays useful in-process even without DB.
            logger.warning(f"NodeHistory persistence disabled: {e}")
            # A hold taken before the failure (e.g. Thread.start) must not
            # outlive it: stop() can no longer reach it (Fable MA seam r2 N3).
            self._close_history_quietly()
            self._history = None

        return True

    def _flush_loop(self) -> None:
        """Periodically flush tracker state to NodeHistoryDB.

        record_observations() throttles per-node, so calling at a fixed
        cadence is safe regardless of tracker churn.
        """
        while not self._stop_event.wait(self.HISTORY_FLUSH_INTERVAL):
            try:
                if not (self._tracker and self._history):
                    continue
                geojson = self._tracker.to_geojson()
                features = (
                    geojson.get("features", [])
                    if isinstance(geojson, dict)
                    else []
                )
                if not features:
                    continue
                self._last_flush_count = self._history.record_observations(features)
            except Exception as e:
                logger.debug(f"node-history flush failed: {e}")

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        if self._writer_thread and self._writer_thread.is_alive():
            self._writer_thread.join(timeout=timeout)
        self._close_history_quietly()  # BEFORE tracker.stop, which must always run
        if self._tracker and hasattr(self._tracker, 'stop'):
            try:
                self._tracker.stop(timeout=timeout)
            except Exception as e:
                logger.error(f"Node tracker stop error: {e}")

    def _close_history_quietly(self) -> None:
        """Release the history's WAL anchor; never raises (Fable MA seam r2 N2)."""
        history = self._history
        if history is not None and hasattr(history, "close"):
            try:
                history.close()
            except Exception as e:
                logger.debug(f"node-history close: {e}")

    def is_alive(self) -> bool:
        # Node tracker is event-driven, always alive if initialized
        return self._tracker is not None

    def get_status(self) -> dict:
        status = {"name": self.name, "alive": self.is_alive()}
        if self._tracker:
            try:
                nodes = self._tracker.get_all_nodes()
                status["node_count"] = len(nodes) if nodes else 0
            except Exception:
                status["node_count"] = 0
        status["history_persistence"] = self._history is not None
        status["last_flush_observations"] = self._last_flush_count
        return status


# =============================================================================
# Service Registry
# =============================================================================

class ServiceRegistry:
    """Manages the lifecycle of all daemon services."""

    def __init__(self):
        self._services: Dict[str, DaemonService] = {}
        self._start_order: List[str] = []

    def register(self, service: DaemonService) -> None:
        """Register a service. Start order follows registration order."""
        self._services[service.name] = service
        self._start_order.append(service.name)
        logger.debug(f"Registered service: {service.name}")

    def start_all(self) -> Dict[str, bool]:
        """Start all services in registration order.

        Returns dict of service_name -> success boolean.
        """
        results = {}
        for name in self._start_order:
            service = self._services[name]
            try:
                success = service.start()
                results[name] = success
                if success:
                    logger.info(f"Started: {name}")
                else:
                    logger.warning(f"Failed to start: {name}")
            except Exception as e:
                logger.error(f"Error starting {name}: {e}")
                results[name] = False
        return results

    def stop_all(self, timeout: float = 5.0) -> None:
        """Stop all services in reverse registration order."""
        for name in reversed(self._start_order):
            service = self._services.get(name)
            if service:
                try:
                    logger.info(f"Stopping: {name}")
                    service.stop(timeout=timeout)
                except Exception as e:
                    logger.error(f"Error stopping {name}: {e}")

    def get_all_status(self) -> Dict[str, dict]:
        """Get status of all registered services."""
        result = {}
        for name, service in self._services.items():
            try:
                result[name] = service.get_status()
            except Exception as e:
                result[name] = {"name": name, "alive": False, "error": str(e)}
        return result

    def restart_service(self, name: str) -> bool:
        """Restart a single service by name."""
        service = self._services.get(name)
        if not service:
            return False
        try:
            service.stop()
            return service.start()
        except Exception as e:
            logger.error(f"Error restarting {name}: {e}")
            return False

    def get_service(self, name: str) -> Optional[DaemonService]:
        """Get a service by name."""
        return self._services.get(name)


# =============================================================================
# Thread Watchdog
# =============================================================================

class ThreadWatchdog:
    """Monitors service threads and restarts dead ones.

    Runs on a configurable interval. For each registered service,
    calls is_alive(). If a service has died, logs the event and
    attempts restart with exponential backoff.
    """

    def __init__(
        self,
        registry: ServiceRegistry,
        interval: int = 60,
        max_restarts: int = 5,
    ):
        self._registry = registry
        self._interval = interval
        self._max_restarts = max_restarts
        self._restart_counts: Dict[str, int] = {}
        self._backoff_until: Dict[str, float] = {}
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        """Start the watchdog background thread."""
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="watchdog"
        )
        self._thread.start()
        logger.info(f"Watchdog started (interval={self._interval}s)")

    def stop(self, timeout: float = 5.0) -> None:
        """Stop the watchdog."""
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=timeout)

    def _loop(self) -> None:
        """Watchdog main loop."""
        while not self._stop_event.is_set():
            self._check_services()
            self._stop_event.wait(self._interval)

    def _check_services(self) -> None:
        """Check all services and restart dead ones."""
        now = time.time()
        for name, status in self._registry.get_all_status().items():
            if status.get("alive", False):
                # Service alive — reset restart counter
                if name in self._restart_counts:
                    self._restart_counts[name] = 0
                continue

            # Service dead — check restart eligibility
            count = self._restart_counts.get(name, 0)
            if count >= self._max_restarts:
                # Already exhausted restarts — log periodically
                if count == self._max_restarts:
                    logger.critical(
                        f"Watchdog: {name} exceeded max restarts "
                        f"({self._max_restarts}), giving up"
                    )
                    self._restart_counts[name] = count + 1
                continue

            # Check backoff timer
            backoff_end = self._backoff_until.get(name, 0)
            if now < backoff_end:
                continue

            # Attempt restart
            logger.warning(
                f"Watchdog: {name} is dead, restarting "
                f"(attempt {count + 1}/{self._max_restarts})"
            )
            success = self._registry.restart_service(name)

            if success:
                logger.info(f"Watchdog: {name} restarted successfully")
                self._restart_counts[name] = 0
            else:
                self._restart_counts[name] = count + 1
                # Exponential backoff: 10s, 20s, 40s, 80s, 160s
                backoff = min(10 * (2 ** count), 300)
                self._backoff_until[name] = now + backoff
                logger.warning(
                    f"Watchdog: {name} restart failed, "
                    f"backoff {backoff}s"
                )

    def get_restart_counts(self) -> Dict[str, int]:
        """Get restart counts for status reporting."""
        return dict(self._restart_counts)


# =============================================================================
# Daemon Controller
# =============================================================================

class DaemonController:
    """Main daemon lifecycle manager."""

    def __init__(self):
        self._stop_event = threading.Event()
        self._registry: Optional[ServiceRegistry] = None
        self._watchdog: Optional[ThreadWatchdog] = None
        self._config: Optional[DaemonConfig] = None
        self._started_at: Optional[datetime] = None
        self._profile_name: str = "auto"

    def start(
        self,
        profile_name: Optional[str] = None,
        config_path: Optional[Path] = None,
        foreground: bool = True,
    ) -> int:
        """Start the daemon.

        Args:
            profile_name: Deployment profile name (or auto-detect).
            config_path: Explicit daemon config YAML path.
            foreground: Run in foreground (for systemd Type=simple).

        Returns:
            Exit code (0 = success).
        """
        # Load deployment profile
        profile = None
        if profile_name and _HAS_PROFILES:
            profile = get_profile_by_name(profile_name)
            self._profile_name = profile_name or "auto"
        elif _HAS_PROFILES:
            profile = load_or_detect_profile()
            self._profile_name = getattr(profile, 'name', 'auto')

        # Load config
        self._config = DaemonConfig.load(
            config_path=config_path, profile=profile
        )

        # Check for existing daemon
        pid_file = self._pid_file_path()
        if pid_file.exists():
            try:
                old_pid = int(pid_file.read_text().strip())
                os.kill(old_pid, 0)  # Check if process exists
                logger.error(
                    f"Daemon already running (PID {old_pid}). "
                    f"Use 'meshanchord stop' first."
                )
                return 1
            except (ProcessLookupError, ValueError):
                # Stale PID file — clean up
                pid_file.unlink(missing_ok=True)
            except PermissionError:
                logger.error(f"Daemon running as different user (PID file: {pid_file})")
                return 1

        # Setup logging
        self._setup_logging()

        logger.info(f"MeshAnchor Daemon v{__version__} starting")
        logger.info(f"Profile: {self._profile_name}")
        logger.info(f"Config: {self._config.to_dict()}")

        # Write PID file
        self._write_pid_file()

        # Register signal handlers
        self._setup_signals()

        # Create and populate service registry
        self._registry = ServiceRegistry()
        self._register_services()

        # Start all services
        self._started_at = datetime.now(timezone.utc)
        results = self._registry.start_all()

        started = sum(1 for v in results.values() if v)
        failed = sum(1 for v in results.values() if not v)
        logger.info(
            f"Services: {started} started, {failed} failed "
            f"({len(results)} total)"
        )

        # RECLAIM the signal handlers. RNS.Reticulum.__init__ installs its own
        # SIGINT/SIGTERM handlers, and it is constructed DURING start_all()
        # above — GatewayBridgeService.start() reaches start_gateway_headless()
        # -> RNSMeshtasticBridge().start(). So the _setup_signals() call before
        # the registry gets overwritten, _handle_stop never runs, and the
        # daemon never shuts down gracefully: no service teardown, no cache
        # flush.
        #
        # Root-caused in MeshForge 2026-08-03, where the identical ordering
        # produced ZERO "Stopping bridge" lines across 24 gateway starts in a
        # day. Registering BEFORE start is not enough — that is precisely why
        # it hides: the registration is right there in the code.
        #
        # _handle_stop stays trivial (set an event); the shutdown work belongs
        # on the main thread, not the signal path (MeshForge #61 was a SIGTERM
        # deadlock from doing it inline).
        self._setup_signals()
        logger.debug(
            "Signal handlers reclaimed after service start "
            "(RNS installs its own during Reticulum init)"
        )

        # Start watchdog
        self._watchdog = ThreadWatchdog(
            self._registry,
            interval=self._config.watchdog_interval,
            max_restarts=self._config.max_restarts,
        )
        self._watchdog.start()

        # Write initial status
        self._write_status_file()

        logger.info("Daemon ready — entering main loop")

        # Main loop
        try:
            self._main_loop()
        except Exception as e:
            logger.error(f"Main loop error: {e}")

        # Shutdown
        return self._shutdown()

    def stop_remote(self) -> int:
        """Send stop signal to running daemon.

        Returns:
            Exit code (0 = success).
        """
        pid_file = self._pid_file_path()
        if not pid_file.exists():
            print("No daemon running (PID file not found)")
            return 1

        try:
            pid = int(pid_file.read_text().strip())
            os.kill(pid, signal.SIGTERM)
            print(f"Stop signal sent to daemon (PID {pid})")
            return 0
        except ProcessLookupError:
            print("Daemon not running (stale PID file)")
            pid_file.unlink(missing_ok=True)
            return 1
        except ValueError:
            print("Invalid PID file")
            return 1
        except PermissionError:
            print("Permission denied — try with sudo")
            return 1

    def status(self, as_json: bool = False) -> int:
        """Display daemon status.

        Args:
            as_json: Output raw JSON instead of formatted text.

        Returns:
            Exit code (0 = running, 1 = not running).
        """
        status_file = self._status_file_path()
        pid_file = self._pid_file_path()

        # Check PID
        running = False
        pid = None
        if pid_file.exists():
            try:
                pid = int(pid_file.read_text().strip())
                os.kill(pid, 0)
                running = True
            except (ProcessLookupError, ValueError, PermissionError):
                pass

        if not running:
            if as_json:
                print(json.dumps({"status": "stopped"}, indent=2))
            else:
                print("MeshAnchor Daemon: stopped")
            return 1

        # Read status file
        if status_file.exists():
            try:
                with open(status_file, 'r') as f:
                    data = json.load(f)

                if as_json:
                    print(json.dumps(data, indent=2))
                else:
                    self._print_status(data, pid)
                return 0
            except (json.JSONDecodeError, OSError) as e:
                if as_json:
                    print(json.dumps({"status": "running", "pid": pid}))
                else:
                    print(f"MeshAnchor Daemon: running (PID {pid})")
                    print(f"  Status file error: {e}")
                return 0
        else:
            if as_json:
                print(json.dumps({"status": "running", "pid": pid}))
            else:
                print(f"MeshAnchor Daemon: running (PID {pid})")
            return 0

    def reload_remote(self) -> int:
        """Send SIGHUP to running daemon for config reload.

        Returns:
            Exit code (0 = success).
        """
        pid_file = self._pid_file_path()
        if not pid_file.exists():
            print("No daemon running")
            return 1

        try:
            pid = int(pid_file.read_text().strip())
            os.kill(pid, signal.SIGHUP)
            print(f"Reload signal sent to daemon (PID {pid})")
            return 0
        except (ProcessLookupError, ValueError, PermissionError) as e:
            print(f"Failed to send reload signal: {e}")
            return 1

    # --- Internal Methods ---

    def _main_loop(self) -> None:
        """Main event loop — wait, write status, ping watchdog."""
        interval = self._config.status_file_interval if self._config else 30
        while not self._stop_event.is_set():
            self._stop_event.wait(interval)
            if not self._stop_event.is_set():
                self._write_status_file()

    def _shutdown(self) -> int:
        """Graceful shutdown sequence."""
        logger.info("Daemon shutting down...")

        # Stop watchdog
        if self._watchdog:
            self._watchdog.stop(timeout=5)

        # Stop services in reverse order
        if self._registry:
            self._registry.stop_all(timeout=5)

        # Shutdown EventBus thread pool
        event_bus.shutdown()

        # Write final status
        self._write_status_file(status="stopped")

        # Remove PID file
        self._remove_pid_file()

        # Flush logging
        logging.shutdown()

        return 0

    def _register_services(self) -> None:
        """Register services based on config and profile."""
        cfg = self._config

        # Order matters — dependencies first
        if cfg.health_probe_enabled:
            self._registry.register(
                HealthProbeService(interval=cfg.health_probe_interval)
            )

        if cfg.node_tracker_enabled:
            self._registry.register(NodeTrackerService())

        if cfg.gateway_enabled:
            self._registry.register(GatewayBridgeService())

        if cfg.mqtt_enabled:
            self._registry.register(
                MQTTSubscriberService(
                    broker=cfg.mqtt_broker, port=cfg.mqtt_port
                )
            )

        if cfg.config_api_enabled:
            self._registry.register(
                ConfigAPIService(port=cfg.config_api_port)
            )

        if cfg.map_server_enabled:
            # MapServerService removed 2026-05-02: meshanchor-map.service is
            # the canonical :5000 map owner (it's also the canonical :5001 WS
            # owner per commit 94d78f21). The previous shim subprocess'd
            # `coverage_map.py --serve` — but that script has no __main__
            # block, so the subprocess exited immediately and the watchdog
            # restart-looped forever (~30s cadence on meshanchor-server
            # 2026-05-02 post-restart). Honor the legacy flag with a clear
            # one-liner so operators flipping `map_server: true` in noc.yaml
            # see why nothing happens and where to redirect.
            logger.warning(
                "noc.yaml `map_server: true` is no-op in daemon mode — "
                "use meshanchor-map.service for the :5000 map server "
                "(see scripts/meshanchor-map.service)"
            )

        if cfg.telemetry_enabled:
            self._registry.register(
                TelemetryPollerService(
                    poll_interval_minutes=cfg.telemetry_poll_interval_minutes
                )
            )

    def _setup_logging(self) -> None:
        """Configure logging for daemon mode."""
        level = getattr(
            logging, (self._config.log_level or "INFO").upper(), logging.INFO
        )
        root = logging.getLogger()
        root.setLevel(level)

        # Remove existing handlers
        root.handlers.clear()

        formatter = logging.Formatter(
            "%(asctime)s [%(name)s] %(levelname)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )

        if self._config.log_file:
            # File-based logging with rotation (10MB, 3 backups)
            log_path = Path(self._config.log_file)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(
                str(log_path),
                maxBytes=10_485_760,
                backupCount=3,
            )
            handler.setFormatter(formatter)
            root.addHandler(handler)
        else:
            # stderr (for journald capture)
            handler = logging.StreamHandler(sys.stderr)
            handler.setFormatter(formatter)
            root.addHandler(handler)

    def _setup_signals(self) -> None:
        """Register signal handlers."""
        signal.signal(signal.SIGTERM, self._handle_stop)
        signal.signal(signal.SIGINT, self._handle_stop)
        signal.signal(signal.SIGHUP, self._handle_reload)

    def _handle_stop(self, signum, frame) -> None:
        """Handle SIGTERM/SIGINT — trigger graceful shutdown."""
        sig_name = signal.Signals(signum).name
        logger.info(f"Received {sig_name} — shutting down")
        self._stop_event.set()

    def _handle_reload(self, signum, frame) -> None:
        """Handle SIGHUP — reload configuration."""
        logger.info("Received SIGHUP — reloading configuration")
        try:
            new_config = DaemonConfig.load()
            self._config = new_config
            logger.info(f"Configuration reloaded: {new_config.to_dict()}")
        except Exception as e:
            logger.error(f"Config reload failed: {e}")

    def _pid_file_path(self) -> Path:
        """Get PID file path."""
        pid_dir = Path(self._config.pid_dir if self._config else "/run/meshanchor")
        return pid_dir / "meshanchord.pid"

    def _status_file_path(self) -> Path:
        """Get status file path."""
        return get_real_user_home() / ".config" / "meshanchor" / "daemon_status.json"

    def _write_pid_file(self) -> None:
        """Write PID file."""
        pid_file = self._pid_file_path()
        try:
            pid_file.parent.mkdir(parents=True, exist_ok=True)
            pid_file.write_text(str(os.getpid()))
            logger.debug(f"PID file written: {pid_file}")
        except OSError as e:
            logger.warning(f"Could not write PID file: {e}")

    def _remove_pid_file(self) -> None:
        """Remove PID file."""
        pid_file = self._pid_file_path()
        try:
            pid_file.unlink(missing_ok=True)
        except OSError:
            pass

    def _write_status_file(self, status: str = "running") -> None:
        """Write JSON status file for meshanchord status command."""
        now = datetime.now(timezone.utc)
        uptime = (
            (now - self._started_at).total_seconds()
            if self._started_at else 0
        )

        data = {
            "daemon": {
                "pid": os.getpid(),
                "started_at": self._started_at.isoformat() if self._started_at else None,
                "uptime_seconds": int(uptime),
                "version": __version__,
                "profile": self._profile_name,
                "status": status,
                # Readers derive staleness from the writer's own cadence
                # (CS-1 observer export; one constant, two consumers).
                "status_file_interval": (
                    self._config.status_file_interval if self._config else 30
                ),
            },
            "services": (
                self._registry.get_all_status() if self._registry else {}
            ),
            "watchdog": {
                "last_check": now.isoformat(),
                "restarts": (
                    self._watchdog.get_restart_counts()
                    if self._watchdog else {}
                ),
            },
            "updated_at": now.isoformat(),
        }

        status_path = self._status_file_path()
        try:
            status_path.parent.mkdir(parents=True, exist_ok=True)
            # Atomic write — write to temp then rename
            tmp_path = status_path.with_suffix('.tmp')
            with open(tmp_path, 'w') as f:
                json.dump(data, f, indent=2, default=str)
            tmp_path.replace(status_path)
        except OSError as e:
            logger.warning(f"Status file write failed: {e}")

    def _print_status(self, data: dict, pid: int) -> None:
        """Print formatted status to terminal."""
        daemon = data.get("daemon", {})
        uptime = daemon.get("uptime_seconds", 0)
        hours = uptime // 3600
        minutes = (uptime % 3600) // 60

        print(f"MeshAnchor Daemon v{daemon.get('version', '?')}")
        print(f"  Status:  {daemon.get('status', 'unknown')}")
        print(f"  PID:     {pid}")
        print(f"  Profile: {daemon.get('profile', '?')}")
        print(f"  Uptime:  {hours}h {minutes}m")
        print()

        services = data.get("services", {})
        if services:
            print("Services:")
            for name, svc in services.items():
                alive = svc.get("alive", False)
                marker = "*" if alive else "-"
                print(f"  {marker} {name}")
                # Show extra stats if available
                stats = svc.get("stats", svc.get("statistics", {}))
                if isinstance(stats, dict):
                    for k, v in list(stats.items())[:3]:
                        print(f"      {k}: {v}")

        watchdog = data.get("watchdog", {})
        restarts = watchdog.get("restarts", {})
        if any(v > 0 for v in restarts.values()):
            print()
            print("Watchdog restarts:")
            for name, count in restarts.items():
                if count > 0:
                    print(f"  {name}: {count}")


# =============================================================================
# CLI Entry Point
# =============================================================================

def main():
    """CLI entry point for meshanchord."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="meshanchord",
        description="MeshAnchor Daemon — Headless NOC Service Manager",
    )
    subparsers = parser.add_subparsers(dest="command", help="Command")

    # start
    start_p = subparsers.add_parser("start", help="Start daemon")
    start_p.add_argument(
        "--profile", type=str, default=None,
        help="Deployment profile (gateway, monitor, full, etc.)",
    )
    start_p.add_argument(
        "--config", type=str, default=None,
        help="Path to daemon.yaml config file",
    )
    start_p.add_argument(
        "--foreground", action="store_true",
        help="Run in foreground (for systemd Type=simple)",
    )

    # stop
    subparsers.add_parser("stop", help="Stop daemon")

    # status
    status_p = subparsers.add_parser("status", help="Show daemon status")
    status_p.add_argument("--json", action="store_true", help="JSON output")

    # restart
    subparsers.add_parser("restart", help="Restart daemon")

    # reload
    subparsers.add_parser("reload", help="Reload configuration (SIGHUP)")

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        return 1

    controller = DaemonController()

    if args.command == "start":
        config_path = Path(args.config) if args.config else None
        return controller.start(
            profile_name=args.profile,
            config_path=config_path,
            foreground=args.foreground,
        )

    elif args.command == "stop":
        return controller.stop_remote()

    elif args.command == "status":
        return controller.status(as_json=args.json)

    elif args.command == "restart":
        controller.stop_remote()
        time.sleep(2)
        return controller.start()

    elif args.command == "reload":
        return controller.reload_remote()

    return 0


if __name__ == "__main__":
    sys.exit(main())
