"""
MeshCore Handler for Gateway Bridge.

Manages MeshCore companion radio connection, message handling, and node tracking
via the meshcore_py library (async, event-driven).

Uses the same dependency injection pattern as MeshtasticHandler:
- config: Gateway configuration
- node_tracker: Unified node tracking
- health: Bridge health monitoring
- stats: Shared statistics dict
- callbacks: Message/status notification

Connection methods (meshcore-cli / meshcore_py):
- Serial (USB): Direct USB to companion radio (e.g. /dev/ttyUSB1 @ 115200)
- TCP/IP:       Network connection to companion radio on WiFi firmware
                or a serial-to-TCP bridge (default port 4000)
- BLE:          Bluetooth LE to companion radio (config ready, handler
                pending meshcore_py BLE transport support)

Typical gateway setup uses two radios on the same host:
  Meshtastic radio  -->  meshtasticd (USB)  -->  TCP :4403  -->  MeshAnchor
  MeshCore radio    -->  USB serial or TCP  ------------------>  MeshAnchor

MeshCore differences from Meshtastic:
- No daemon (MeshAnchor connects directly via meshcore_py)
- Async API (wrapped in dedicated asyncio event loop thread)
- Pure radio (no MQTT/internet origin — all messages are radio)
- Up to 64 hops (vs 7 for Meshtastic)
- Max text payload: ~160 bytes

Requires: pip install meshcore (Python 3.10+)
"""

import asyncio
from utils.boundary_timing import timed_boundary
import logging
import threading
import time
from collections import deque
from datetime import datetime
from queue import Full, Queue
from typing import TYPE_CHECKING, Any, Callable, Deque, Dict, List, Optional

from ._meshcore_ingress import note_ingress_queue_full
from .base_handler import BaseMessageHandler
from .canonical_message import CanonicalMessage
from .config import GatewayConfig
from .meshcore_radio_config import (
    MeshCoreRadioConfig,
    _coerce_float,
    _coerce_int,
    _empty_radio_state,
)
from .meshcore_contact_capture_mixin import MeshCoreContactCaptureMixin
from .meshcore_observer_mixin import MeshCoreObserverMixin
from .meshcore_dm_ack_mixin import MeshCoreDmAckMixin
from .meshcore_oracle_mixin import MeshCoreOracleMixin
from .meshcore_dm_reply import PendingDmAcks
from .meshcore_ingress import (
    InboundChannelPolicy,
    apply_inbound_policy,
    channel_name_for,
    UNNAMED_SLOT,
    disclose_channel_ingress,
    format_channel_metrics,
    reach_of,
    parse_meshcore_channel_text as _parse_meshcore_channel_text,
)
from .meshcore_radio_ops_mixin import MeshCoreRadioOpsMixin
from .reconnect import ReconnectConfig, ReconnectStrategy
from utils.meshcore_connection import (
    ConnectionMode as _MCConnectionMode,
    acquire_for_connect,
    detect_meshcore_devices,
    get_connection_manager as _get_meshcore_connection_manager,
    validate_meshcore_device,
)
from utils.safe_import import safe_import

if TYPE_CHECKING:
    from .bridge_health import BridgeHealthMonitor
    from .node_tracker import UnifiedNodeTracker

logger = logging.getLogger(__name__)

# A lost session's close is bounded: an unbounded await parked the loop
# holding the persistent registration and ignoring stop (teardown review r1
# LOW-2). Same bound as the sync disconnect().
_TEARDOWN_CLOSE_TIMEOUT_S = 5.0
# A connect only counts as a reconnect SUCCESS (resetting the backoff) once
# the session has stayed up this long — a session that dies at once keeps
# backing off instead of reconnecting every few seconds (r1 LOW-1).
_SESSION_STABLE_S = 60.0



# meshcore_py is an optional external dependency
_meshcore_mod, _HAS_MESHCORE = safe_import('meshcore')

# Re-exports kept for backward compatibility with Phase 4a tests, which
# import _empty_radio_state / _coerce_* from this module.
__all__ = [
    "MeshCoreHandler",
    "MeshCoreSimulator",
    "_HAS_MESHCORE",
    "_clear_active_handler",
    "_coerce_float",
    "_coerce_int",
    "_empty_radio_state",
    "_meshcore_mod",
    "detect_meshcore_devices",
    "get_active_handler",
]


# Split to its own module 2026-08-09 (MF025 line cap); re-exported here so
# existing `from gateway.meshcore_handler import MeshCoreSimulator` consumers
# keep working — it stays in __all__ above.
from gateway.meshcore_simulator import MeshCoreSimulator


# Egress (send entry points, outbound worker, _send_message, the delivery
# record helpers) split to meshcore_outbound_mixin 2026-10-24 (MF025);
# the two helpers are re-exported for existing importers.
from .meshcore_outbound_mixin import (  # noqa: E402,F401
    MeshCoreOutboundMixin, _companion_refused, _record_tx,
)


class MeshCoreHandler(MeshCoreRadioOpsMixin, MeshCoreDmAckMixin, MeshCoreOracleMixin,
                      MeshCoreContactCaptureMixin, MeshCoreObserverMixin,
                      MeshCoreOutboundMixin,
                      BaseMessageHandler):
    """
    Handles MeshCore companion radio connection and message processing.

    Wraps the async meshcore_py library in a threaded interface compatible
    with the gateway bridge's synchronous handler pattern.

    Args:
        config: Gateway configuration object
        node_tracker: Unified node tracker instance
        health: Bridge health monitor instance
        stop_event: Threading event for graceful shutdown
        stats: Shared statistics dictionary
        stats_lock: Lock for thread-safe stats updates
        message_queue: Queue for messages to be bridged
        message_callback: Callback for received messages
        status_callback: Callback for status changes
        should_bridge: Callback to check routing rules
    """

    def __init__(
        self,
        config: GatewayConfig,
        node_tracker: 'UnifiedNodeTracker',
        health: 'BridgeHealthMonitor',
        stop_event: threading.Event,
        stats: Dict[str, Any],
        stats_lock: threading.Lock,
        message_queue,  # Queue for meshcore->bridge messages
        message_callback: Optional[Callable] = None,
        status_callback: Optional[Callable] = None,
        should_bridge: Optional[Callable] = None,
    ):
        super().__init__(
            config=config,
            node_tracker=node_tracker,
            health=health,
            stop_event=stop_event,
            stats=stats,
            stats_lock=stats_lock,
            message_queue=message_queue,
            message_callback=message_callback,
            status_callback=status_callback,
            should_bridge=should_bridge,
        )

        # Connection state (handler-specific)
        self._meshcore = None  # meshcore_py MeshCore instance or simulator
        self._loop = None      # Dedicated asyncio event loop
        self._subscriptions = []
        # Periodic-advert heartbeat task handle (asyncio.Task | None).
        # Spawned post-connect when meshcore.advert_heartbeat_sec > 0;
        # cancelled in _async_disconnect.
        self._advert_heartbeat_task = None

        # Outbound message queue (bridge loop → MeshCore handler)
        self._send_queue: Queue = Queue(maxsize=100)

        # Reconnection strategy
        self._reconnect = ReconnectStrategy(
            config=ReconnectConfig(
                initial_delay=2.0,
                max_delay=60.0,
                multiplier=2.0,
                jitter=0.15,
                max_attempts=10,
            )
        )

        # Simulation mode detection
        meshcore_config = getattr(config, 'meshcore', None)
        self._simulation_mode = (
            not _HAS_MESHCORE
            or (meshcore_config and getattr(meshcore_config, 'simulation_mode', False))
        )

        # Channel message polling fallback (for meshcore_py #1232 bug)
        self._last_channel_poll = 0.0
        self._channel_poll_interval = (
            getattr(meshcore_config, 'channel_poll_interval_sec', 5)
            if meshcore_config else 5
        )

        # Dual-path tracking: event subscription + polling reconciliation
        # Messages seen via event subscription (content_hash -> timestamp)
        self._event_msg_hashes: Dict[str, float] = {}
        # Messages discovered via polling (content_hash -> timestamp)
        self._poll_msg_hashes: Dict[str, float] = {}
        self._channel_hash_lock = threading.Lock()
        self._channel_hash_window = 120  # seconds to keep hashes

        # Channel message metrics (dual-path tracking for upstream bug #1232)
        self._channel_metrics = {
            'event_received': 0,      # Messages received via event subscription
            'poll_discovered': 0,     # Messages discovered via polling
            'event_missed': 0,        # Found by poll but not by event
            'duplicate_reconciled': 0,  # Same message seen from both paths
            'poll_cycles': 0,         # Total poll cycles run
            'last_event_time': None,  # Timestamp of last event-delivered msg
            'last_poll_time': None,   # Timestamp of last poll-delivered msg
        }
        # Inbound source-slot policy (2026-09-18) — ONE predicate for the
        # event leg AND the poll leg, keyed on the wire's channel_idx.
        self._inbound_policy = InboundChannelPolicy(getattr(config, 'meshcore', None))
        self._metrics_log_interval = 50  # Log summary every N poll cycles

        # Chat ring buffer — feeds the daemon's HTTP chat API and TUI.
        # Bounded so a long-running daemon can't grow unbounded; 200 entries
        # is ~30 min of moderate chat or ~6 hours of fleet-rate adverts.
        self._chat_buffer: Deque[Dict[str, Any]] = deque(maxlen=200)
        self._chat_buffer_lock = threading.Lock()
        self._chat_seq = 0  # Monotonically increasing entry id

        # Radio config cache + setter wrappers (Phase 4a read, Phase 4b
        # writes) live in MeshCoreRadioConfig. The handler only exposes
        # thin delegates so existing callers keep working.
        self._radio = MeshCoreRadioConfig(self)

        # Directed-DM replies awaiting their path ACK (prototype 2026-08-28).
        # Only touched from the handler's asyncio loop.
        self._dm_acks = PendingDmAcks()
        # BIC-2 MA 1b: one on-disk row per bridged reply DM. A store that
        # cannot open leaves None; every reply then bumps
        # meshcore_dm_store_unavailable (never silent, never fatal).
        try:
            from .dm_delivery import DmDeliveryStore
            self._dm_store = DmDeliveryStore()
        except Exception as e:
            self._dm_store = None
            logger.warning(f"DM delivery store unavailable — bridged reply "
                           f"outcomes will not be kept on disk: {e}")

        # Register as the active handler for cross-module access (config_api).
        _set_active_handler(self)

        # Mesh oracle (read-only "ask dude-AI over MeshCore" responder) — the
        # MeshCore leg. MeshCore is MeshAnchor's domain, so this is where
        # MeshCore nodes reach the oracle. Default OFF; inert unless
        # MESHANCHOR_ORACLE_ENABLED is set (self._oracle stays None and the RX
        # hooks are no-ops). Read-only — never controls services or mutates.
        self._oracle = None
        # A BUILD FAILURE must not be indistinguishable from "off by
        # design". Both leave self._oracle None, so without this the
        # posture surface (and anyone reading it) reports a broken oracle
        # as a deliberately disabled one — honest_failure_modes #1, and #9:
        # the swallow now leaves a witness a reader can see, not a debug
        # line nobody greps.
        self._oracle_error = None
        try:
            self._oracle = self._build_meshcore_oracle_responder()
        except Exception as e:  # pragma: no cover - never break handler init
            self._oracle_error = f"{type(e).__name__}: {e}"
            logger.warning(f"meshcore oracle FAILED to build: {e}")

    def connect(self) -> bool:
        """MeshCore connection is managed by run_loop() via async _connect()."""
        logger.warning("MeshCoreHandler.connect() called directly; use run_loop()")
        return False

    def run_loop(self) -> None:
        """
        Main loop for MeshCore connection.

        Creates a dedicated asyncio event loop in this thread and runs
        the async connection/event handler until stop_event is set.
        """
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._async_run())
        except Exception as e:
            logger.error(f"MeshCore event loop error: {e}")
        finally:
            try:
                self._loop.run_until_complete(self._loop.shutdown_asyncgens())
            except Exception as e:
                logger.debug(f"Async cleanup error: {e}")
            self._loop.close()
            self._loop = None

    async def _async_run(self) -> None:
        """Run the main loop; on ANY exit — return, exception, cancel —
        DM watches still pending get a witness, never silence (Fable r5)."""
        try:
            await self._async_run_loop()
        finally:
            self._abandon_dm_acks_at_stop()

    async def _async_run_loop(self) -> None:
        """
        Async main loop with auto-reconnect.

        Manages connection lifecycle, event subscription, and outbound
        message processing. Uses ReconnectStrategy for backoff.
        """
        while not self._stop_event.is_set():
            # every iteration, connected or not: a DM watch whose window
            # closes during a reconnect still gets its outcome (BIC-2 MA 1a)
            self._sweep_dm_acks()
            try:
                if not self._connected:
                    if not self._reconnect.should_retry():
                        logger.warning("MeshCore reconnection: max attempts reached, resetting")
                        self._reconnect.reset()
                        await self._async_wait(self._reconnect.config.max_delay)
                        continue

                    logger.info(
                        f"Attempting MeshCore connection "
                        f"(attempt {self._reconnect.attempts + 1})"
                    )
                    self.health.record_connection_event("meshcore", "retry")
                    await self._connect()

                    if self._connected:
                        # success is recorded once the session proves stable
                        self._session_up_since = time.monotonic()
                        self.health.record_connection_event("meshcore", "connected")
                        logger.info("MeshCore connection established")
                        self._inbound_policy.log_posture(self)
                        self._notify_status("meshcore_connected")
                    else:
                        self._reconnect.record_failure()
                        delay = self._reconnect.get_delay()
                        await self._async_wait(delay)
                        continue

                # Connected — process events and outbound messages
                if self._connected:
                    up_since = getattr(self, "_session_up_since", None)
                    if up_since is not None and time.monotonic() - up_since >= _SESSION_STABLE_S:
                        self._reconnect.record_success()
                        self._session_up_since = None
                    await self._process_outbound()
                    await self._poll_channel_messages()

                await self._async_wait(0.1)

            except (OSError, ConnectionError) as e:
                category = self.health.record_error("meshcore", e)
                logger.warning(f"MeshCore connection error ({category}): {e}")
                await self._handle_disconnection(str(e))
                self._reconnect.record_failure()
                delay = self._reconnect.get_delay()
                await self._async_wait(delay)
            except Exception as e:
                category = self.health.record_error("meshcore", e)
                logger.error(f"MeshCore loop error ({category}): {e}")
                self.health.record_connection_event("meshcore", "error", str(e))
                # the same end as the OSError branch: teardown + disconnected
                # status + health event (r1 INFO-2)
                await self._handle_disconnection(str(e))
                self._reconnect.record_failure()
                delay = self._reconnect.get_delay()
                await self._async_wait(delay)

    async def _connect(self) -> None:
        """Connect to MeshCore companion radio or start simulator."""
        try:
            if self._simulation_mode:
                logger.info("MeshCore: starting in simulation mode")
                self._meshcore = MeshCoreSimulator()
                await self._meshcore.start()
                self._setup_simulator_events()
                self._observer_note_unwired("simulation mode")
                self._connected = True
                return

            # Real connection via meshcore_py
            if not _HAS_MESHCORE:
                logger.error("meshcore_py not installed (pip install meshcore)")
                return

            meshcore_config = getattr(self.config, 'meshcore', None)
            if not meshcore_config:
                logger.error("MeshCore configuration not found")
                return

            MeshCore = _meshcore_mod.MeshCore
            conn_type = getattr(meshcore_config, 'connection_type', 'serial')
            device_path = getattr(meshcore_config, 'device_path', '/dev/ttyUSB1')
            baud_rate = getattr(meshcore_config, 'baud_rate', 115200)

            # RF egress attach backstop (2026-08-09 MF review, ported): the
            # companion is a REAL LoRa radio on serial/TCP — the socket
            # tripwire cannot see serial and the meshtastic sweeps do not
            # cover these methods. Under pytest, refuse the live attach
            # unless the test declared tx_guard.allow_meshcore_egress();
            # staying disconnected is the same path a box with no companion
            # radio takes.
            from utils.tx_guard import (
                meshcore_attach_allowed, note_meshcore_attach_blocked,
            )
            if not meshcore_attach_allowed():
                note_meshcore_attach_blocked(f"{conn_type}:{device_path}")
                return

            # All real connect paths go through the connection manager so
            # short-lived consumers (TUI probes, future CLI helpers) can see
            # who owns the radio. See utils.meshcore_connection.
            if conn_type not in ('serial', 'tcp'):
                logger.error(f"Unsupported MeshCore connection type: {conn_type}")
                return

            with acquire_for_connect(owner="gateway-bridge",
                                     lock_timeout=30.0) as got_lock:
                if not got_lock:
                    logger.error(
                        "MeshCore connect aborted — could not acquire "
                        "MESHCORE_CONNECTION_LOCK or persistent owner active"
                    )
                    return

                if conn_type == 'serial':
                    # Pre-flight: verify device exists and is accessible.
                    # validate_meshcore_device internally acquires the lock,
                    # but we already hold it — pass through the unlocked
                    # probe via MeshCoreConnection? No: we own the lock for
                    # the connect window, so a re-acquire would deadlock.
                    # Use the internal unlocked probe directly.
                    from utils.meshcore_connection import _probe_device_unlocked
                    preflight = _probe_device_unlocked(
                        device_path, baud_rate, timeout=2.0,
                    )
                    if not preflight['exists']:
                        logger.error(f"MeshCore device not found: {device_path}")
                        logger.info("Run 'Detect Devices' from the MeshCore TUI menu, "
                                    "or check USB connection")
                        return
                    if not preflight['readable']:
                        logger.error(
                            f"MeshCore device not accessible: {preflight['error']}"
                        )
                        return
                    if preflight['responds']:
                        logger.info(f"MeshCore device responds on {device_path}")
                    else:
                        logger.warning(
                            f"MeshCore device at {device_path} exists but "
                            "did not respond to probe — attempting connection anyway"
                        )

                    logger.info(f"Connecting to MeshCore via serial: {device_path}")
                    with timed_boundary("meshcore.connect_serial",
                                        target=device_path, threshold_s=5.0):
                        self._meshcore = await MeshCore.create_serial(
                            device_path, baud_rate
                        )
                    persistent_mode = _MCConnectionMode.SERIAL
                    persistent_device: Optional[str] = device_path
                else:  # conn_type == 'tcp'
                    tcp_host = getattr(meshcore_config, 'tcp_host', 'localhost')
                    tcp_port = getattr(meshcore_config, 'tcp_port', 4000)
                    logger.info(
                        f"Connecting to MeshCore via TCP: {tcp_host}:{tcp_port}"
                    )
                    with timed_boundary("meshcore.connect_tcp",
                                        target=f"{tcp_host}:{tcp_port}",
                                        threshold_s=5.0):
                        self._meshcore = await MeshCore.create_tcp(
                            tcp_host, tcp_port
                        )
                    persistent_mode = _MCConnectionMode.TCP
                    persistent_device = f"{tcp_host}:{tcp_port}"

                # Subscribe to events
                self._subscribe_events()

                # Start auto-fetching messages
                if getattr(meshcore_config, 'auto_fetch_messages', True):
                    await self._meshcore.start_auto_message_fetching()

                self._connected = True

                # Publish ourselves as the persistent owner BEFORE the lock
                # context releases — short-lived consumers see the link
                # immediately on lock release without a race window.
                _get_meshcore_connection_manager().register_persistent(
                    self._meshcore,
                    self._loop,
                    owner="gateway-bridge",
                    mode=persistent_mode,
                    device=persistent_device,
                )

            # Best-effort: prime the radio-state cache. Failures are logged
            # but don't fail the connect — the cache is purely informational.
            try:
                await self._refresh_radio_state()
            except Exception as e:
                logger.warning(f"Initial radio-state refresh failed: {e}")

            # Session 3: optional desired-state push + drift report. Opt-in
            # via gateway.json[meshcore].apply_desired_on_connect — never
            # writes the radio without an explicit operator OK.
            try:
                self._apply_desired_and_log_drift()
            except Exception as e:
                logger.warning(f"Desired-config apply skipped: {e}")

            # Radio clock: measured on every connect; written only on
            # opt-in (sync_clock_on_connect) — see gateway.meshcore_clock.
            # (Simulation returned above — this is the real-radio path only.)
            try:
                await self._sync_clock_on_connect()
            except Exception as e:
                logger.warning(f"MeshCore clock check skipped: {e}")

            # Periodic advert heartbeat — keep the NOC's name/coords/pubkey
            # inside neighbors' contact-share TTL so portables can introduce
            # us to others. Disabled when interval <= 0.
            self._start_advert_heartbeat()

        except Exception as e:
            logger.error(f"Failed to connect to MeshCore: {e}")
            # The session may already be OPEN and subscribed (e.g. the fetch
            # start raised after _subscribe_events): close it, don't leak it.
            await self._teardown_session()

    def _subscribe_events(self) -> None:
        """Subscribe to meshcore_py events for message and node tracking."""
        if not self._meshcore:
            return

        try:
            EventType = _meshcore_mod.EventType

            # Direct messages
            sub = self._meshcore.subscribe(
                EventType.CONTACT_MSG_RECV, self._on_contact_message
            )
            self._subscriptions.append(sub)

            # Channel messages
            sub = self._meshcore.subscribe(
                EventType.CHANNEL_MSG_RECV, self._on_channel_message
            )
            self._subscriptions.append(sub)

            # Node advertisements
            sub = self._meshcore.subscribe(
                EventType.ADVERTISEMENT, self._on_advertisement
            )
            self._subscriptions.append(sub)

            # Delivery confirmations
            sub = self._meshcore.subscribe(EventType.ACK, self._on_ack)
            self._subscriptions.append(sub)
            # Allowlisted contact capture (repliable_contacts; inert if empty)
            self._init_contact_capture(EventType)
            # CS-1 observer: RX_LOG_DATA -> local broker (inert unless enabled)
            self._init_observer(EventType)

            logger.debug("MeshCore event subscriptions registered")

        except Exception as e:
            logger.error(f"Failed to subscribe to MeshCore events: {e}")

    def _setup_simulator_events(self) -> None:
        """Register event handlers with the simulator."""
        sim = self._meshcore
        if isinstance(sim, MeshCoreSimulator):
            sim.subscribe('CONTACT_MSG_RECV', self._on_contact_message)
            sim.subscribe('CHANNEL_MSG_RECV', self._on_channel_message)
            sim.subscribe('ADVERTISEMENT', self._on_advertisement)

    async def _on_contact_message(self, event: Any) -> None:
        """Handle incoming MeshCore direct message."""
        try:
            msg = CanonicalMessage.from_meshcore(event)

            # Mirror to chat buffer regardless of routing-rule decision —
            # operators want to see incoming traffic in the TUI even when
            # bridging is suppressed for a given source.
            self.record_chat_message(
                direction="rx",
                text=msg.content or "",
                channel=None,  # a DM has no slot by design (pane renders "DM")
                sender=msg.source_address,
                reach=reach_of(getattr(event, 'payload', None)),
            )

            # Mesh oracle (read-only): answer a query DIRECTED back to the
            # sender. A handled query is consumed (NOT bridged onward) UNLESS the
            # oracle is in bridge-through mode (MESHANCHOR_ORACLE_CONSUME=0), in
            # which case it answers AND lets the command bridge so the far mesh
            # sees the activity. A DM has no channel → identity-gated only
            # (channel=None) via MESHANCHOR_ORACLE_MESHCORE_ALLOWLIST or answer-all.
            if self._oracle is not None:
                try:
                    reply = self._oracle.handle(msg.source_address, msg.content, None)
                    if reply is not None and self._oracle.consume:
                        return
                except Exception as e:
                    logger.debug(f"meshcore oracle handle error: {e}")

            # A DM STAYS A DM (operator declaration 2026-10-07; parity port of
            # MeshForge's ingress-enumeration row 3). It is never queued for
            # the bridge: no egress preserves DM-ness across meshes, so
            # bridging it meant re-broadcasting it on the Meshtastic channel
            # and fanning it out over LXMF (the 09-20 drill's `[MC:7eb0fa28]
            # ?status` on Meshtastic/RNS was exactly this). Not the router's
            # call, not ORACLE_CONSUME=0's, and not `bridge_dms`' — that key
            # was never read. The oracle above still answers DIRECTED; the
            # chat buffer and callback are local, not a bridge.
            with self._stats_lock:
                self.stats['meshcore_rx'] = self.stats.get('meshcore_rx', 0) + 1
                self.stats['meshcore_dm_kept'] = (
                    self.stats.get('meshcore_dm_kept', 0) + 1)
            logger.info(
                f"MeshCore DM from {str(msg.source_address or '?')[:12]} kept "
                f"as a DM — not bridged (DMs stay DMs, declared 2026-10-07)")

            # Notify callback
            if self._message_callback:
                try:
                    self._message_callback(msg)
                except Exception as e:
                    logger.error(f"Message callback error: {e}")

        except Exception as e:
            logger.error(f"Error processing MeshCore direct message: {e}")

    async def _on_channel_message(self, event: Any) -> None:
        """Handle incoming MeshCore channel (broadcast) message via event."""
        try:
            msg = CanonicalMessage.from_meshcore(event)
            msg.is_broadcast = True
            disclose_channel_ingress(self, event, msg)

            # Track for dual-path reconciliation
            content_hash = self._compute_channel_hash(msg)
            now = time.monotonic()
            is_poll_dup = False

            with self._channel_hash_lock:
                self._event_msg_hashes[content_hash] = now
                self._channel_metrics['event_received'] += 1
                self._channel_metrics['last_event_time'] = datetime.now().isoformat()

                # Check if polling already found this message
                if content_hash in self._poll_msg_hashes:
                    self._channel_metrics['duplicate_reconciled'] += 1
                    is_poll_dup = True

            if is_poll_dup:
                logger.debug("Channel message already delivered via poll, skipping event path")
                return

            # Mirror to chat buffer (independent of routing-rule outcome).
            # The slot is metadata['channel'] (09-18); CanonicalMessage has no
            # .channel, so getattr read None and the pane showed "? ?".
            self.record_chat_message(
                direction="rx",
                text=msg.content or "",
                channel=(msg.metadata or {}).get('channel'),
                sender=msg.source_address,
                reach=reach_of(getattr(event, 'payload', None)),
            )

            # Mesh oracle (read-only): a query on a whitelisted channel is
            # answered to the GROUP on the private reply slot (the asker is a
            # display name, not a contact; DMs get a directed reply) and consumed.
            # The channel the oracle gates on is the DEVICE's name for the
            # wire's slot index (2026-09-18) — never a word parsed out of the
            # text, which is the sending node's NAME ("meshanchor p4: wx") and
            # let Public queries through for months. The text still yields
            # the sender label and the query body (source_address is empty
            # for channel messages). Per-sender cooldown also dedups the
            # event-vs-poll dual delivery.
            slot = (msg.metadata or {}).get('channel')
            dev_name = channel_name_for(self, slot)
            if self._oracle is not None:
                try:
                    _, sender, query = _parse_meshcore_channel_text(msg.content)
                    who = sender or msg.source_address or ""
                    # Never None on this leg: None is the DM leg's token and
                    # the reply closure routes on it (UNNAMED_SLOT's comment).
                    gate_name = dev_name.lower() if dev_name else UNNAMED_SLOT
                    logger.debug(
                        f"oracle channel gate: slot={slot} name={gate_name} "
                        f"(from the device table, not the text)")
                    reply = self._oracle.handle(who, query, gate_name)
                    # consume (default) stops here; bridge-through
                    # (MESHANCHOR_ORACLE_CONSUME=0) answers AND lets the command
                    # bridge to the other mesh for cross-mesh visibility.
                    if reply is not None and self._oracle.consume:
                        return
                except Exception as e:
                    logger.debug(f"meshcore oracle (channel) handle error: {e}")

            # Inbound source-slot policy — the 2026-09-18 leak, closed on the
            # REAL index. Same predicate as the poll leg below.
            if not apply_inbound_policy(self, msg, dev_name):
                return

            if self._should_bridge and not self._should_bridge(msg):
                logger.debug("MeshCore channel message blocked by routing rules")
                return

            if self._message_queue is not None:
                try:
                    self._message_queue.put_nowait(msg)
                    with self._stats_lock:
                        self.stats.setdefault('meshcore_rx', 0)
                        self.stats['meshcore_rx'] += 1
                except Full:
                    note_ingress_queue_full(self, "event", msg)

            if self._message_callback:
                try:
                    self._message_callback(msg)
                except Exception as e:
                    logger.error(f"Channel message callback error: {e}")

        except Exception as e:
            logger.error(f"Error processing MeshCore channel message: {e}")

    async def _on_advertisement(self, event: Any) -> None:
        """Handle MeshCore node advertisement (discovery)."""
        try:
            from .node_tracker import UnifiedNode

            payload = getattr(event, 'payload', None)
            if not payload:
                return

            # Extract node info from advertisement
            adv_name = ''
            pubkey = ''
            if isinstance(payload, dict):
                adv_name = payload.get('adv_name', '') or payload.get('name', '')
                pubkey = payload.get('pubkey_prefix', '') or payload.get('public_key', '')
            else:
                adv_name = getattr(payload, 'adv_name', '') or getattr(payload, 'name', '')
                raw_key = getattr(payload, 'public_key', b'')
                if isinstance(raw_key, bytes):
                    pubkey = raw_key.hex()[:12]
                else:
                    pubkey = str(raw_key)[:12] if raw_key else ''

            if not pubkey:
                return

            node_id = f"meshcore:{pubkey}"
            node = UnifiedNode(
                id=node_id,
                name=adv_name or f"MC-{pubkey[:6]}",
                network="meshcore",
            )

            # Set optional fields if available
            if hasattr(node, 'meshcore_pubkey'):
                node.meshcore_pubkey = pubkey

            # Stamp OUR receipt clock before handing it over. add_node()
            # only merges into an EXISTING node, and it is _merge_node's
            # update_seen() that sets last_seen — so without this a node
            # heard exactly ONCE stayed at last_seen=None forever (measured
            # 2026-09-21: 14 of 22 meshcore nodes on meshanchor-server).
            # This is the only honest "last heard" the contacts pane has:
            # last_advert is the SENDER's clock and lastmod is the firmware's
            # record-modified sync cursor, neither a receipt time.
            node.update_seen()

            self.node_tracker.add_node(node)
            logger.debug(f"MeshCore node discovered: {adv_name} ({pubkey[:8]})")

        except Exception as e:
            logger.error(f"Error processing MeshCore advertisement: {e}")

    async def _on_ack(self, event: Any) -> None:
        """Handle MeshCore delivery acknowledgment."""
        try:
            payload = getattr(event, 'payload', {})
            logger.debug(f"MeshCore ACK received: {payload}")
            with self._stats_lock:
                self.stats.setdefault('meshcore_acks', 0)
                self.stats['meshcore_acks'] += 1
            # Directed-DM reply correlation (MeshCoreDmAckMixin): an ACK
            # whose code matches a watched send closes the syn/ack loop —
            # feed it back to the originating mesh.
            self._correlate_dm_ack(payload)
        except Exception as e:
            logger.debug(f"Error processing MeshCore ACK: {e}")

    async def _poll_channel_messages(self) -> None:
        """
        Dual-path polling for channel messages.

        meshcore_py CHANNEL_MSG_RECV events sometimes don't fire (#1232).
        This method actively polls for new messages and reconciles with the
        event subscription path. Metrics track when events fire vs when
        polling catches them, providing data for upstream bug analysis.
        """
        now = time.monotonic()
        if now - self._last_channel_poll < self._channel_poll_interval:
            return
        self._last_channel_poll = now

        if not self._meshcore or not self._connected:
            return

        # Only poll in real mode (not simulation)
        if self._simulation_mode:
            return

        with self._channel_hash_lock:
            self._channel_metrics['poll_cycles'] += 1
            poll_cycle = self._channel_metrics['poll_cycles']

        try:
            if not hasattr(self._meshcore, 'commands'):
                return

            # Retrieve any pending channel messages
            messages = []
            if hasattr(self._meshcore.commands, 'get_channel_messages'):
                with timed_boundary("meshcore.get_channel_messages"):
                    messages = await self._meshcore.commands.get_channel_messages()
            elif hasattr(self._meshcore.commands, 'get_messages'):
                with timed_boundary("meshcore.get_messages"):
                    messages = await self._meshcore.commands.get_messages()

            if not messages:
                # Periodic metric logging
                if poll_cycle % self._metrics_log_interval == 0:
                    self._log_channel_metrics()
                return

            for raw_msg in messages:
                try:
                    msg = CanonicalMessage.from_meshcore(raw_msg)
                    msg.is_broadcast = True

                    content_hash = self._compute_channel_hash(msg)
                    is_event_dup = False

                    with self._channel_hash_lock:
                        self._poll_msg_hashes[content_hash] = now
                        self._channel_metrics['last_poll_time'] = (
                            datetime.now().isoformat()
                        )

                        if content_hash in self._event_msg_hashes:
                            # Event already delivered this message
                            self._channel_metrics['duplicate_reconciled'] += 1
                            is_event_dup = True
                        else:
                            # Event MISSED this message — poll found it
                            self._channel_metrics['poll_discovered'] += 1
                            self._channel_metrics['event_missed'] += 1

                    if is_event_dup:
                        continue  # Already processed via event path

                    # Process the message (event path missed it)
                    logger.debug(
                        f"Poll discovered channel message missed by event: "
                        f"{msg.content[:30]}..."
                    )

                    # Same inbound source-slot predicate as the event leg —
                    # a filter on one leg alone would leak every message the
                    # other leg happened to carry.
                    if not apply_inbound_policy(self, msg):
                        continue

                    if self._should_bridge and not self._should_bridge(msg):
                        continue

                    if self._message_queue is not None:
                        try:
                            self._message_queue.put_nowait(msg)
                            with self._stats_lock:
                                self.stats.setdefault('meshcore_rx', 0)
                                self.stats['meshcore_rx'] += 1
                        except Full:
                            note_ingress_queue_full(self, "poll", msg)

                    if self._message_callback:
                        try:
                            self._message_callback(msg)
                        except Exception as e:
                            logger.error(f"Poll message callback error: {e}")

                except Exception as e:
                    logger.debug(f"Error processing polled channel message: {e}")

        except Exception as e:
            logger.debug(f"Channel poll error: {e}")

        # Cleanup old hash entries
        self._cleanup_channel_hashes()

        # Periodic metric logging
        if poll_cycle % self._metrics_log_interval == 0:
            self._log_channel_metrics()

    def _compute_channel_hash(self, msg: CanonicalMessage) -> str:
        """Compute content hash for channel message dedup across paths."""
        import hashlib
        key = f"{msg.source_address}:{msg.content}"
        return hashlib.sha256(key.encode()).hexdigest()[:16]

    def _cleanup_channel_hashes(self) -> None:
        """Remove expired entries from dual-path hash maps."""
        now = time.monotonic()
        cutoff = now - self._channel_hash_window

        with self._channel_hash_lock:
            expired_event = [k for k, v in self._event_msg_hashes.items()
                             if v < cutoff]
            for k in expired_event:
                del self._event_msg_hashes[k]

            expired_poll = [k for k, v in self._poll_msg_hashes.items()
                            if v < cutoff]
            for k in expired_poll:
                del self._poll_msg_hashes[k]

    def _log_channel_metrics(self) -> None:
        """Log periodic summary of channel message dual-path metrics."""
        with self._channel_hash_lock:
            m = self._channel_metrics.copy()
        line = format_channel_metrics(m, self._inbound_policy)
        if line:
            logger.info(line)

    def get_channel_metrics(self) -> dict:
        """Get channel message dual-path metrics snapshot."""
        with self._channel_hash_lock:
            m = self._channel_metrics.copy()
        m['channel_suppressed'] = self._inbound_policy.suppressed
        m['inbound_policy'] = self._inbound_policy.describe()
        return m

    def disconnect(self) -> None:
        """Disconnect from MeshCore companion radio."""
        self._stop_feed()
        session = self._meshcore
        if self._meshcore and self._loop:
            try:
                future = asyncio.run_coroutine_threadsafe(
                    self._async_disconnect(), self._loop
                )
                future.result(timeout=_TEARDOWN_CLOSE_TIMEOUT_S)
            except Exception as e:
                logger.debug(f"Error during MeshCore disconnect: {e}")

        self._connected = False
        self._meshcore = None
        self._subscriptions.clear()
        # Drop OUR persistent registration (identity, never the owner name:
        # the same rule as _teardown_session — teardown review r1 INFO-1)
        # so future short-lived consumers can probe the device freely.
        try:
            mgr = _get_meshcore_connection_manager()
            if session is not None and mgr.get_meshcore() is session:
                mgr.unregister_persistent()
        except Exception as e:
            logger.warning(f"MeshCore persistent unregister failed: {e}")
        # Release the module-level handle if we were the active handler.
        _clear_active_handler(self)
        self._notify_status("meshcore_disconnected")

    # ─────────────────────────────────────────────────────────────────
    # Chat buffer — feeds /api/chat/* in config_api and the TUI handler.
    #
    # The gateway daemon owns the radio's serial port; the TUI runs in a
    # separate process and can't open it directly. Instead, the TUI polls
    # an HTTP endpoint that pulls from this in-memory buffer, and POSTs
    # outbound messages back through send_text().
    # ─────────────────────────────────────────────────────────────────

    def record_chat_message(
        self,
        direction: str,
        text: str,
        channel: Optional[int] = None,
        sender: Optional[str] = None,
        destination: Optional[str] = None,
        reach: Optional[str] = None,
    ) -> None:
        """Append a chat entry to the ring buffer.

        Called from RX handlers (channel + DM) and from outbound send
        wrappers. `direction` is "rx" or "tx". Other fields are best-effort.
        """
        with self._chat_buffer_lock:
            self._chat_seq += 1
            self._chat_buffer.append({
                "id": self._chat_seq,
                "ts": time.time(),
                "direction": direction,
                "channel": channel,
                "sender": sender,
                "destination": destination,
                "reach": reach,
                "text": text,
            })

    def get_recent_chat(self, since_id: int = 0, limit: int = 200) -> List[Dict[str, Any]]:
        """Return chat entries with id > since_id (oldest first), capped at `limit`.

        Polling clients pass the largest id they've seen; the buffer is a
        ring, so very-stale `since_id` values just get the full buffer.
        """
        with self._chat_buffer_lock:
            out = [e for e in self._chat_buffer if e["id"] > since_id]
        return out[-limit:] if limit and len(out) > limit else out

    def get_known_channels(self) -> List[Dict[str, Any]]:
        """Best-effort snapshot of channel slots seen in the chat buffer.

        Returns the channels we've actually carried traffic on (with
        last-seen timestamp). For a full firmware-side slot list, the
        TUI uses meshcore_py directly when the daemon is stopped — that
        path lives in /tmp/meshcore_chat.py and operator runbooks.
        """
        with self._chat_buffer_lock:
            seen: Dict[int, float] = {}
            for entry in self._chat_buffer:
                ch = entry.get("channel")
                if ch is None:
                    continue
                seen[ch] = max(seen.get(ch, 0.0), entry["ts"])
        return [{"channel": ch, "last_seen": ts} for ch, ts in sorted(seen.items())]


    async def _async_disconnect(self) -> None:
        """Async disconnect cleanup."""
        # Stop the heartbeat before tearing down the wire — sending an
        # advert into a half-closed connection just spams "disconnected"
        # warnings into the log.
        self._cancel_advert_heartbeat()
        if self._meshcore:
            try:
                if isinstance(self._meshcore, MeshCoreSimulator):
                    await self._meshcore.stop()
                elif hasattr(self._meshcore, 'disconnect'):
                    await self._meshcore.disconnect()
                elif hasattr(self._meshcore, 'close'):
                    await self._meshcore.close()
            except Exception as e:
                logger.debug(f"Error closing MeshCore connection: {e}")

    async def _teardown_session(self) -> None:
        """THE one way a lost session ends, so the next connect can succeed.

        Close the session, drop our references and subscriptions, and drop
        OUR persistent registration — only if the registered link IS this
        session (a foreign owner is never ours to unregister).

        Before 2026-11-19 the loop-exception paths left the registration in
        place, and ``acquire_for_connect`` refuses while ANY persistent owner
        is registered — including our own ``gateway-bridge`` — so the
        handler never reconnected until a process restart (CS-1 review r4).
        """
        session = self._meshcore
        self._connected = False
        self._session_up_since = None
        try:
            await asyncio.wait_for(self._async_disconnect(), _TEARDOWN_CLOSE_TIMEOUT_S)
        except asyncio.TimeoutError:
            logger.warning("MeshCore session close timed out after %.0fs — "
                           "dropping the session anyway", _TEARDOWN_CLOSE_TIMEOUT_S)
        except Exception as e:
            logger.debug(f"Disconnect cleanup error: {e}")
        self._meshcore = None
        self._subscriptions.clear()
        if session is None:
            return
        try:
            mgr = _get_meshcore_connection_manager()
            if mgr.get_meshcore() is session:
                mgr.unregister_persistent()
        except Exception as e:  # a stuck registration blocks every reconnect: say so
            logger.warning(f"MeshCore persistent unregister failed: {e}")

    async def _handle_disconnection(self, reason: str = "") -> None:
        """Handle lost MeshCore connection."""
        logger.info(f"MeshCore connection lost: {reason}")
        await self._teardown_session()

        self.health.record_connection_event("meshcore", "disconnected", reason)
        self._notify_status("meshcore_disconnected")

    async def _async_wait(self, seconds: float) -> None:
        """
        Async wait that checks stop_event for early termination.

        Args:
            seconds: Maximum time to wait.
        """
        end_time = time.monotonic() + seconds
        while time.monotonic() < end_time:
            if self._stop_event.is_set():
                return
            remaining = end_time - time.monotonic()
            await asyncio.sleep(min(0.1, remaining))

    def test_connection(self) -> bool:
        """
        Test MeshCore device availability.

        For serial connections, checks if the device path exists.
        For TCP, attempts a socket connection.

        Returns:
            True if device appears available.
        """
        meshcore_config = getattr(self.config, 'meshcore', None)
        if not meshcore_config:
            return False

        conn_type = getattr(meshcore_config, 'connection_type', 'serial')
        if conn_type == 'serial':
            import os
            device_path = getattr(meshcore_config, 'device_path', '/dev/ttyUSB1')
            return os.path.exists(device_path)
        elif conn_type == 'tcp':
            import socket
            tcp_host = getattr(meshcore_config, 'tcp_host', 'localhost')
            tcp_port = getattr(meshcore_config, 'tcp_port', 4000)
            sock = None
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.settimeout(5)
                result = sock.connect_ex((tcp_host, tcp_port))
                return result == 0
            except (OSError, Exception):
                return False
            finally:
                if sock:
                    try:
                        sock.close()
                    except Exception:
                        pass
        return False


# ─────────────────────────────────────────────────────────────────────
# Module-level active-handler accessor.
#
# config_api lives in a different module but the same process; it needs
# read/write access to the running MeshCoreHandler without import-cycle
# tangles. This pattern matches gateway_cli's `_active_bridge` — at most
# one handler is active per daemon process.
# ─────────────────────────────────────────────────────────────────────

_active_handler: Optional["MeshCoreHandler"] = None
_active_handler_lock = threading.Lock()


def _set_active_handler(handler: "MeshCoreHandler") -> None:
    global _active_handler
    with _active_handler_lock:
        _active_handler = handler


def _clear_active_handler(handler: "MeshCoreHandler") -> None:
    """Clear only if the caller is the currently-registered handler.

    Without the identity check, a stale disconnect from a previous
    handler could clobber a freshly-connected one.
    """
    global _active_handler
    with _active_handler_lock:
        if _active_handler is handler:
            _active_handler = None


def get_active_handler() -> Optional["MeshCoreHandler"]:
    """Return the currently-registered MeshCoreHandler, or None.

    Callers (e.g. config_api chat endpoints) should treat None as
    "MeshCore not configured / not connected" and return 503.
    """
    with _active_handler_lock:
        return _active_handler
