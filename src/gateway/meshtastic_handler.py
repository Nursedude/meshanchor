"""
Meshtastic Handler for RNS Bridge.

Manages Meshtastic connection, message handling, and node tracking.
Extracted from rns_bridge.py for maintainability (Issue #6).

Uses dependency injection for shared state:
- config: Gateway configuration
- node_tracker: Unified node tracking
- health: Bridge health monitoring
- stats: Shared statistics dict
- callbacks: Message/status notification
"""

import logging
import subprocess
import threading
import time
from datetime import datetime
from queue import Full
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

import gateway.bridge_trace as bridge_trace
from .base_handler import (
    BaseMessageHandler, dual_path_dedup_enabled, dual_path_dedup_window_s,
    get_rf_tx_registry,
)
from .canonical_message import packet_is_broadcast  # the ONE rule (F15)
from .wire_ids import packet_origin  # the ONE sender rule (wire `from`)
from .config import GatewayConfig
from .node_tracker import UnifiedNode
from .reconnect import ReconnectStrategy
# Meshtastic connection — optional gateway in MeshAnchor
try:
    from utils.meshtastic_connection import (
        clear_stale_connections, get_connection_manager, wait_for_cooldown
    )
    _HAS_MESHTASTIC_CONN = True
except ImportError:
    _HAS_MESHTASTIC_CONN = False
    clear_stale_connections = lambda: None
    get_connection_manager = lambda: None
    wait_for_cooldown = lambda: None
try:
    from utils.websocket_server import broadcast_message
except ImportError:
    def broadcast_message(*args, **kwargs):
        pass
from utils.boundary_timing import timed_boundary
from utils.hop_header import packet_hops
from utils.radio_send import (
    SendUnknown, cli_env, cli_result, raise_if_maybe_sent)
from utils.safe_import import safe_import
from utils.service_check import check_service
from utils.tx_guard import (
    DEFAULT_MESH_TCP_PORT, assert_iface_tx_allowed, assert_tx_allowed,
)

if TYPE_CHECKING:
    from .bridge_health import BridgeHealthMonitor
    from .node_tracker import UnifiedNodeTracker

logger = logging.getLogger(__name__)


# pubsub is an external dependency (pypubsub) - keep safe_import
pub, _HAS_PUBSUB = safe_import('pubsub', 'pub')


class MeshtasticHandler(BaseMessageHandler):
    """
    Handles Meshtastic connection and message processing.

    This class manages the Meshtastic side of the bridge:
    - Connection establishment and reconnection
    - Message receiving and sending
    - Node tracking updates
    - Health monitoring

    Args:
        config: Gateway configuration object
        node_tracker: Unified node tracker instance
        health: Bridge health monitor instance
        stop_event: Threading event for graceful shutdown
        stats: Shared statistics dictionary
        stats_lock: Lock for thread-safe stats updates
        message_queue: Queue for messages to be bridged to RNS
        message_callback: Callback for received messages
        status_callback: Callback for status changes
    """

    def __init__(
        self,
        config: GatewayConfig,
        node_tracker: 'UnifiedNodeTracker',
        health: 'BridgeHealthMonitor',
        stop_event: threading.Event,
        stats: Dict[str, Any],
        stats_lock: threading.Lock,
        message_queue,  # Queue for mesh->rns messages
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
        self._interface = None
        self._conn_manager = None
        self._pubsub_handler = None

        # Track whether we already warned that meshtasticd appears to be down.
        # Reset on a successful connect so a fresh outage re-emits the warning.
        self._service_down_warned = False

        # Reconnection strategy
        self._reconnect = ReconnectStrategy.for_meshtastic()

        # Network topology reference (optional)
        self._network_topology = None

    @property
    def interface(self):
        """Get the Meshtastic interface."""
        return self._interface

    def set_network_topology(self, topology) -> None:
        """Set network topology reference for relay node tracking."""
        self._network_topology = topology

    def run_loop(self) -> None:
        """
        Main loop for Meshtastic connection with auto-reconnect.

        Uses ReconnectStrategy for exponential backoff with jitter.
        Records events to BridgeHealthMonitor for metrics.
        """
        while not self._stop_event.is_set():
            try:
                if not self._connected:
                    if not self._reconnect.should_retry():
                        logger.warning("Meshtastic reconnection: max attempts reached, resetting")
                        self._reconnect.reset()
                        self._stop_event.wait(self._reconnect.config.max_delay)
                        continue

                    # After 3 consecutive failures, check for CLOSE-WAIT zombies.
                    # meshtasticd only allows ONE TCP client — a zombie connection
                    # blocks all reconnection. Detect and clear it early (3 attempts
                    # ≈ 7 seconds) instead of waiting for all 10 to exhaust.
                    if self._reconnect.attempts == 3:
                        cleared = clear_stale_connections(self.config.meshtastic.port)
                        if cleared:
                            self.health.record_connection_event(
                                "meshtastic", "self_healed",
                                "Cleared zombie CLOSE-WAIT connection"
                            )
                            self._reconnect.reset()

                    logger.info(f"Attempting Meshtastic connection "
                               f"(attempt {self._reconnect.attempts + 1})...")
                    self.health.record_connection_event("meshtastic", "retry")
                    self.connect()

                    if self._connected:
                        self._reconnect.record_success()
                        self.health.record_connection_event("meshtastic", "connected")
                        logger.info("Meshtastic connection established")
                    else:
                        self._reconnect.record_failure()
                        self._reconnect.wait(self._stop_event)
                        continue

                if self._connected:
                    self._poll()

                self._stop_event.wait(1)

            except (BrokenPipeError, ConnectionResetError, OSError) as e:
                category = self.health.record_error("meshtastic", e)
                logger.warning(f"Meshtastic connection error ({category}): {e}")
                self._handle_connection_lost()
                self.health.record_connection_event("meshtastic", "disconnected", str(e))
                self._reconnect.record_failure()
                self._reconnect.wait(self._stop_event)
            except Exception as e:
                category = self.health.record_error("meshtastic", e)
                logger.error(f"Meshtastic loop error ({category}): {e}")
                self._connected = False
                self.health.record_connection_event("meshtastic", "error", str(e))
                self._reconnect.record_failure()
                self._reconnect.wait(self._stop_event)

    def connect(self) -> bool:
        """
        Connect to Meshtastic via TCP using singleton connection manager.

        Returns:
            True if connection successful, False otherwise.
        """
        if not _HAS_PUBSUB:
            logger.warning("pubsub not available, using CLI fallback")
            self._connected = self._test_cli()
            return self._connected

        # Advisory pre-flight: warn if meshtasticd not detected, but attempt
        # connection anyway — service may be running outside systemd (Docker, manual).
        # Warn once per outage; further retries log at DEBUG to avoid log spam.
        status = check_service('meshtasticd')
        if not status.available:
            if not self._service_down_warned:
                logger.warning("meshtasticd service check: %s (attempting connection anyway)",
                               status.message)
                if status.fix_hint:
                    logger.info("Fix: %s", status.fix_hint)
                self._service_down_warned = True
            else:
                logger.debug("meshtasticd still unavailable: %s", status.message)

        try:
            host = self.config.meshtastic.host
            port = self.config.meshtastic.port

            logger.info(f"Connecting to Meshtastic at {host}:{port}")

            # Use singleton connection manager to prevent connection conflicts
            # meshtasticd only allows ONE TCP client - this ensures we share
            self._conn_manager = get_connection_manager(host, port)

            # Acquire persistent connection (stays open for message receiving)
            if not self._conn_manager.acquire_persistent(owner="gateway_bridge"):
                logger.error("Could not acquire persistent Meshtastic connection")
                self._connected = False
                return False

            # Get the interface for operations
            self._interface = self._conn_manager.get_interface()

            if self._interface is None:
                logger.error("Failed to get Meshtastic interface from connection manager")
                self._connected = False
                return False

            # Subscribe to messages (store reference for proper unsubscribe)
            def on_receive(packet, interface):
                self._on_receive(packet)

            self._pubsub_handler = on_receive
            pub.subscribe(self._pubsub_handler, "meshtastic.receive")

            # Get initial node list
            self._update_nodes()

            self._connected = True
            self._service_down_warned = False
            logger.info("Connected to Meshtastic via connection manager")
            self._notify_status("meshtastic_connected")
            return True

        except Exception as e:
            logger.error(f"Failed to connect to Meshtastic: {e}")
            self._connected = False
            return False

    def disconnect(self) -> None:
        """Disconnect from Meshtastic via connection manager."""
        # Unsubscribe from pub/sub
        try:
            from pubsub import pub
            if self._pubsub_handler:
                pub.unsubscribe(self._pubsub_handler, "meshtastic.receive")
                self._pubsub_handler = None
        except Exception as e:
            logger.debug(f"Pubsub unsubscribe during disconnect: {e}")

        # Release persistent connection through the manager
        if self._conn_manager:
            try:
                self._conn_manager.release_persistent()
            except Exception as e:
                logger.debug(f"Error releasing persistent connection: {e}")

        self._interface = None
        self._connected = False

    def _record_direct_sent(self, result, source: Optional[str],
                            destination=None) -> None:
        """SENT for a successful direct send, on the leg ``source>meshtastic``
        (BIC-2 slice 2b, MeshForge twin f5c6a26d). Before it a direct send
        from this handler was counted nowhere. The id is the packet id when
        the library returned one, else a collision-free synthesized id.
        Fenced: the message is already on the air, so a counter error never
        fails the send — it leaves a witness instead (hfm #9). Lazy import:
        a module-level delivery_counters import deadlocked threaded startup
        (2026-06-06)."""
        try:
            from gateway import delivery_counters as dc
            from gateway.delivery_legs import synth_id
            pkt = getattr(result, 'id', None)
            has_pkt = (isinstance(pkt, int) and not isinstance(pkt, bool)
                       and pkt > 0)
            dc.record(dc.DeliveryState.SENT,
                      msg_id=f"mesh-{pkt:08x}" if has_pkt else synth_id("mesh"),
                      protocol="meshtastic", source=source,
                      recipient=bridge_trace.mesh_recipient(destination))
        except Exception as e:
            logger.debug(f"delivery counter SENT not recorded: {e}")
            with self._stats_lock:
                self.stats['delivery_record_errors'] = (
                    self.stats.get('delivery_record_errors', 0) + 1)

    def send_text(self, message: str, destination: str = None, channel: int = 0,
                  *, source: Optional[str] = None,
                  record_sent: bool = True) -> bool:
        """
        Send a text message to Meshtastic network.

        Args:
            message: Text content to send
            destination: Destination node ID (None for broadcast)
            channel: Channel index to send on
            source: the transport the message came from — names the BIC-2
                delivery leg ``source>meshtastic``; omitted, ``?>meshtastic``
            record_sent: False when a persistent-queue sender calls this and
                the queue's mark_delivered already owns the SENT

        Returns:
            True if message sent successfully, False otherwise.
        """
        message = self._truncate_if_needed(message, destination=destination)

        if not self._connected:
            logger.warning("Not connected to Meshtastic")
            return False

        try:
            if self._interface:
                # For broadcasts, use ^all instead of None
                dest = destination if destination else "^all"
                logger.debug(f"Sending to Meshtastic: dest={dest}, ch={channel}, msg={message[:50]}")
                assert_iface_tx_allowed(
                    self._interface, kind="tcp_sendtext",
                    detail=f"meshtastic_handler.send_text dest={dest}",
                    default_host=self.config.meshtastic.host)
                with timed_boundary("meshtasticd.send_text", target=str(dest)):
                    result = self._interface.sendText(
                        message,
                        destinationId=dest,
                        channelIndex=channel
                    )
                if result is None or result is False:
                    logger.warning(f"sendText returned {result} — TX may have failed "
                                   f"(dest={dest}, ch={channel})")
                    return False
                logger.debug(f"sendText returned: {result}")
                # Dual-path dedup (mirror of MeshForge f02ad82): record
                # broadcast TX so the OTHER path to this radio can suppress
                # its duplicate. Registration unconditional/cheap;
                # suppression flag-gated at the check side.
                if not destination:
                    get_rf_tx_registry().register(message)
                if record_sent:
                    self._record_direct_sent(result, source, destination)
                return True
            else:
                # Fallback to CLI
                ok = self._send_via_cli(message, destination, channel)
                if ok and record_sent:   # no packet id on this path
                    self._record_direct_sent(None, source, destination)
                return ok
        except Exception as e:
            self._raise_if_maybe_sent(e, message, destination,
                                      live=record_sent, source=source)
            logger.error(f"Failed to send to Meshtastic: {e}")
            with self._stats_lock:
                self.stats['errors'] += 1
            return False

    def queue_send(self, payload: Dict) -> bool:
        """
        Send handler for persistent queue - Meshtastic destination.

        Args:
            payload: Dictionary with 'message', 'destination', 'channel' keys

        Returns:
            True if sent successfully, False otherwise.
        """
        destination = payload.get('destination')
        message = self._truncate_if_needed(payload.get('message', ''),
                                           destination=destination)
        channel = payload.get('channel', 0)

        # Dispatch-time dual-path dedup re-check (gated, broadcast only) —
        # mirror of MeshForge 2d205b7; see MQTTBridgeHandler.queue_send for
        # the race this closes. Suppress-only-on-hit: True marks the queue
        # entry done (the content IS on the radio, via the other path).
        if (not destination and dual_path_dedup_enabled(self.config)
                and get_rf_tx_registry().seen_within(
                    message, dual_path_dedup_window_s(self.config))):
            with self._stats_lock:
                self.stats['dispatch_dedup_suppressed'] = (
                    self.stats.get('dispatch_dedup_suppressed', 0) + 1)
            logger.info(
                f"Queue dispatch suppressed (dual-path dedup — already on "
                f"RF): {message[:50]}...")
            return True

        if not self._connected:
            return False

        try:
            if self._interface:
                dest = destination if destination else "^all"
                assert_iface_tx_allowed(
                    self._interface, kind="tcp_sendtext",
                    detail=f"meshtastic_handler queue send dest={dest}",
                    default_host=self.config.meshtastic.host)
                with timed_boundary("meshtasticd.send_text", target=str(dest)):
                    result = self._interface.sendText(message, destinationId=dest, channelIndex=channel)
                if result is None or result is False:
                    logger.warning(f"Queue sendText returned {result} — TX may have failed")
                    return False
                # Dual-path dedup: see send_text — same registration for
                # the persistent-queue dispatch path.
                if not destination:
                    get_rf_tx_registry().register(message)
                return True
            return False
        except Exception as e:
            self._raise_if_maybe_sent(e, message, destination)
            logger.error(f"Queue send to Meshtastic failed: {e}")
            return False

    @staticmethod
    def _raise_if_maybe_sent(exc, message: str, destination, *,
                             live: bool = False, source=None) -> None:
        """SEND-2: this interface is a USB radio on a box with no meshtasticd.
        ``live`` = no queue row will say how it ended, so the trace must."""
        try:
            if isinstance(exc, SendUnknown):
                raise exc
            raise_if_maybe_sent(exc)
        except SendUnknown as e:
            if not destination:   # the other path must not add a second copy
                get_rf_tx_registry().register(message)
            if live:
                bridge_trace.mark("unknown", "meshtastic", source=source,
                                  recipient=bridge_trace.mesh_recipient(destination),
                                  reason=e.result.reason)
            raise

    def test_connection(self) -> bool:
        """
        Test Meshtastic connection via TCP socket.

        Returns:
            True if connection test passes, False otherwise.
        """
        sock = None
        try:
            import socket
            host = self.config.meshtastic.host
            port = self.config.meshtastic.port
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(5)
            with timed_boundary("meshtasticd.tcp_probe",
                                target=f"{host}:{port}"):
                result = sock.connect_ex((host, port))
            return result == 0
        except (OSError, Exception) as e:
            logger.debug(f"Meshtastic connection test failed: {e}")
            return False
        finally:
            if sock:
                try:
                    sock.close()
                except Exception as e:
                    logger.debug(f"Socket close during cleanup: {e}")

    def _on_receive(self, packet: dict) -> None:
        """Handle incoming Meshtastic message."""
        try:
            decoded = packet.get('decoded', {})
            portnum = decoded.get('portnum')

            # Update node info
            # Sender from the WIRE `from`, never the node-DB string (None for a
            # node the lib's DB lacks; neighbour-set otherwise) -- the ONE rule
            # shared with the preset bridge (MF bbae6ee8).
            from_id = packet_origin(packet)
            if from_id:
                node = UnifiedNode.from_meshtastic({
                    'num': int(from_id[1:], 16),   # always '!' + 8 hex here
                    'snr': packet.get('rxSnr'),
                    'hopsAway': packet_hops(packet),   # None = the header cannot say
                })
                node.mark_heard()
                self.node_tracker.add_node(node)

            # Extract relay node (Meshtastic 2.6+)
            relay_node = packet.get('relayNode')
            if relay_node and relay_node > 0:
                self._discover_relay_node(relay_node, from_id, packet)

            # Handle text messages
            if portnum == 'TEXT_MESSAGE_APP':
                self._handle_text_message(packet, decoded, from_id)

        except Exception as e:
            logger.error(f"Error processing Meshtastic message: {e}")

    def _handle_text_message(self, packet: dict, decoded: dict, from_id: str) -> None:
        """Process a text message from Meshtastic."""
        # Import BridgedMessage locally to avoid circular imports
        from .rns_bridge import BridgedMessage

        payload = decoded.get('payload', b'')
        if isinstance(payload, bytes):
            text = payload.decode('utf-8', errors='ignore')
        else:
            text = str(payload)

        to_id = packet.get('toId')
        msg = BridgedMessage(
            source_network="meshtastic",
            source_id=from_id,
            destination_id=to_id,
            content=text,
            is_broadcast=packet_is_broadcast(packet),
            metadata={
                'channel': packet.get('channel', 0),
                'snr': packet.get('rxSnr'),
            }
        )

        # Store incoming message for UI/history
        try:
            from commands import messaging
            # Convert broadcast marker to None — on the one rule (F15)
            if packet_is_broadcast(packet):
                to_id = None
            messaging.store_incoming(
                from_id=from_id,
                content=text,
                network="meshtastic",
                to_id=to_id,
                channel=packet.get('channel', 0),
                snr=packet.get('rxSnr'),
                rssi=packet.get('rxRssi'),
            )
        except Exception as e:
            logger.debug(f"Could not store incoming message: {e}")

        # Broadcast to WebSocket for real-time web UI updates
        try:
            broadcast_message({
                'from_id': from_id,
                'to_id': to_id,
                'content': text,
                'channel': packet.get('channel', 0),
                'snr': packet.get('rxSnr'),
                'rssi': packet.get('rxRssi'),
                'timestamp': datetime.now().isoformat(),
                'is_broadcast': to_id is None,
            })
        except Exception as e:
            logger.debug(f"Could not broadcast to WebSocket: {e}")

        # Queue for bridging if routing rules allow it (non-blocking to prevent deadlock)
        if self._message_queue is not None:
            # Check routing rules before queueing
            if self._should_bridge and not self._should_bridge(msg):
                logger.debug(f"Message from {from_id} blocked by routing rules")
            else:
                try:
                    self._message_queue.put_nowait(msg)
                except Full:
                    logger.warning("Mesh→RNS queue full, dropping message")
                    with bridge_trace.message(msg, "meshtastic"):
                        bridge_trace.mark("failed", "bridge", reason="bridge queue full")
                    with self._stats_lock:
                        self.stats['errors'] += 1
                        # A message lost before any attempt: count both halves
                        # so attempted = delivered + dropped + pending.
                        self.stats['mesh_to_rns_attempted'] = (
                            self.stats.get('mesh_to_rns_attempted', 0) + 1)
                        self.stats['mesh_to_rns_dropped'] = (
                            self.stats.get('mesh_to_rns_dropped', 0) + 1)

        # Notify callback
        if self._message_callback:
            try:
                self._message_callback(msg)
            except Exception as e:
                logger.error(f"Message callback error: {e}")

    def _discover_relay_node(self, relay_byte: int, from_id: str, packet: dict) -> None:
        """
        Discover relay node from Meshtastic 2.6+ relayNode field.

        The relayNode field only contains the last byte of the relay node's ID.
        We try to match it against known nodes or create a placeholder.
        """
        try:
            if relay_byte <= 0 or relay_byte > 255:
                return

            # Try to find existing node matching this last byte
            for node in self.node_tracker.get_meshtastic_nodes():
                if node.meshtastic_id:
                    try:
                        node_num = int(node.meshtastic_id[1:], 16)
                        if (node_num & 0xFF) == relay_byte:
                            # Found the relay node - update topology
                            if self._network_topology and from_id:
                                self._network_topology.add_edge(
                                    source_id=node.id,
                                    dest_id=from_id,
                                    hops=1,
                                    snr=packet.get('rxSnr'),
                                    rssi=packet.get('rxRssi'),
                                )
                            logger.debug(f"Relay path: {node.meshtastic_id} -> {from_id}")
                            return
                    except (ValueError, TypeError):
                        continue

            # No match - create partial relay node for tracking
            partial_id = f"!????{relay_byte:02x}"
            node = UnifiedNode(
                id=partial_id,
                name=f"Relay-{relay_byte:02x}",
                network="meshtastic",
                meshtastic_id=partial_id,
            )
            self.node_tracker.add_node(node)

            # Add topology edge from unknown relay to sender
            if self._network_topology and from_id:
                self._network_topology.add_edge(
                    source_id=partial_id,
                    dest_id=from_id,
                    hops=1,
                    snr=packet.get('rxSnr'),
                    rssi=packet.get('rxRssi'),
                )

            logger.info(f"Discovered relay node via packet routing: {partial_id}")

        except Exception as e:
            logger.debug(f"Error discovering relay node: {e}")

    def _poll(self) -> None:
        """Poll Meshtastic for health check and updates."""
        if self._interface:
            try:
                # Check if interface is still connected
                if hasattr(self._interface, 'isConnected'):
                    if not self._interface.isConnected:
                        logger.warning("Meshtastic connection lost (isConnected=False)")
                        self._handle_connection_lost()
                        return
                # Also check if we can access basic properties (catches broken pipes)
                if hasattr(self._interface, 'nodes'):
                    _ = len(self._interface.nodes)
            except (BrokenPipeError, ConnectionResetError, OSError) as e:
                logger.warning(f"Meshtastic connection lost: {e}")
                self._handle_connection_lost()
                return
            except Exception as e:
                logger.debug(f"Meshtastic health check error: {e}")

    def _handle_connection_lost(self) -> None:
        """Handle lost meshtastic connection - cleanup and prepare for reconnect."""
        logger.info("Handling lost Meshtastic connection...")
        self._connected = False

        # Release the persistent connection properly
        if self._conn_manager:
            try:
                self._conn_manager.release_persistent()
            except Exception as e:
                logger.debug(f"Error releasing connection after loss: {e}")

        # Unsubscribe from pub/sub to avoid stale callbacks
        try:
            from pubsub import pub
            if self._pubsub_handler:
                pub.unsubscribe(self._pubsub_handler, "meshtastic.receive")
                self._pubsub_handler = None
        except Exception as e:
            logger.debug(f"Pubsub unsubscribe error: {e}")

        self._interface = None
        self._notify_status("meshtastic_disconnected")

        # Wait for cooldown before reconnect attempt
        wait_for_cooldown()

    def _update_nodes(self) -> None:
        """Update node tracker with Meshtastic nodes."""
        if not self._interface:
            return

        try:
            my_info = self._interface.getMyNodeInfo()
            my_id = my_info.get('num', 0)

            for node_id, node_data in self._interface.nodes.items():
                is_local = node_data.get('num') == my_id
                node = UnifiedNode.from_meshtastic(node_data, is_local=is_local)
                self.node_tracker.add_node(node)

        except Exception as e:
            logger.error(f"Error updating Meshtastic nodes: {e}")

    def _cli_host(self) -> str:
        """host[:port] for the meshtastic CLI — the configured port too, so a
        second meshtasticd on 4404 is not probed on 4403 (10-30 review #4)."""
        host = self.config.meshtastic.host
        port = self._cli_port()
        # The CLI splits --host on ':', so an IPv6 literal cannot carry a
        # port — it gets the default port rather than an unparseable string.
        if port == DEFAULT_MESH_TCP_PORT or ":" in host:
            return host
        return f"{host}:{port}"

    def _cli_port(self) -> int:
        try:
            return int(getattr(self.config.meshtastic, "port", None) or DEFAULT_MESH_TCP_PORT)
        except (TypeError, ValueError):
            return DEFAULT_MESH_TCP_PORT

    def _test_cli(self) -> bool:
        """Test Meshtastic CLI availability."""
        try:
            from utils.cli import find_meshtastic_cli
            cli_path = find_meshtastic_cli()
            if not cli_path:
                logger.debug("Meshtastic CLI not found")
                return False

            # CLI shells out to meshtasticd; subprocess timeout is 10s
            with timed_boundary("meshtasticd.cli_info", threshold_s=10.0):
                # Explicit host: a bare CLI auto-detects a serial port by
                # USB VID and can open an RNode rnsd holds (10-30 audit).
                result = subprocess.run(
                    [cli_path, '--host', self._cli_host(), '--info'],
                    capture_output=True,
                    timeout=10
                )
            return result.returncode == 0
        except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError) as e:
            logger.debug(f"Meshtastic CLI test failed: {e}")
            return False

    def _send_via_cli(self, message: str, destination: str = None, channel: int = 0) -> bool:
        """Send via Meshtastic CLI as fallback."""
        # RF egress chokepoint — outside the try, so a refusal cannot be
        # absorbed into the "CLI send failed" path. Subprocess egress is
        # invisible to any in-process socket tripwire.
        # The SAME target the CLI is aimed at (_cli_host), port included.
        assert_tx_allowed(self.config.meshtastic.host,
                          DEFAULT_MESH_TCP_PORT if ":" in self.config.meshtastic.host
                          else self._cli_port(),
                          kind="meshtastic_cli",
                          detail=f"meshtastic_handler._send_via_cli text={message[:40]!r}")
        try:
            from utils.cli import find_meshtastic_cli
            cli_path = find_meshtastic_cli() or 'meshtastic'
            cmd = [cli_path, '--host', self._cli_host(), '--sendtext', message]
            if destination:
                cmd.extend(['--dest', destination])
            if channel > 0:
                cmd.extend(['--ch-index', str(channel)])

            # CLI fallback shells out to meshtasticd; subprocess timeout is 30s
            with timed_boundary("meshtasticd.cli_send",
                                target=destination or "broadcast",
                                threshold_s=30.0):
                result = subprocess.run(cmd, capture_output=True, timeout=30,
                                        text=True, env=cli_env())
            return cli_result(result.returncode, result.stdout).accepted()
        except subprocess.TimeoutExpired as e:
            return cli_result(None, e.stdout).accepted()
        except SendUnknown:
            raise
        except Exception as e:
            logger.error(f"CLI send failed: {e}")
            return False

