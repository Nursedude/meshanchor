"""
Gateway Configuration Management
Handles persistent configuration for RNS-Meshtastic bridge
"""

import json
import os
import re
import shutil
import time
from pathlib import Path
from dataclasses import dataclass, asdict, field
from typing import Optional, List, Dict, Any, Tuple
import logging

from utils.safe_import import safe_import
from .routing_vocab import (  # noqa: F401 — re-exported
    DEFAULT_ROUTE_ALLOWLIST, DEFAULT_ROUTE_OPEN, DEFAULT_ROUTE_SOURCE,
    validate_default_route)
from utils.paths import get_real_user_home, atomic_write_text_preserving
from gateway.config_migrations import (
    CONFIG_SCHEMA_VERSION, check_schema_version, keep_pre_migration_copy,
    migrate_stale_http_port)

logger = logging.getLogger(__name__)

# Import config drift validation (optional)
_validate_gateway_rns_config, _HAS_CONFIG_DRIFT = safe_import(
    'utils.config_drift', 'validate_gateway_rns_config'
)


# =============================================================================
# ECHO-LOOP INVARIANT
# =============================================================================

# Canonical bridge-tag prefixes. Content already carrying one of these has
# crossed SOME bridge and must NEVER cross another — re-bridging tagged
# content is the cross-gateway echo-amplification loop (the p4 self-echo,
# 2026-05-26; moc ST<->LF mesh_bridge loop, 2026-06-03). This is the SSOT
# for the tag set: the meshtastic_reemit force-union below references it, and
# mesh_bridge imports it for its is-already-bridged drop. Mirrors MeshForge's
# is_already_bridged BRIDGE_TAG_PREFIXES (kept identical by a parity-pin test
# on the MeshForge side). Operators may ADD prefixes, never remove these.
ECHO_LOOP_INVARIANT_PREFIXES = [
    "[MeshCore]", "[MC:", "[RNS:", "[ch0:", "[ch1:", "[Mesh:",
]

# The wire tag MeshtasticBroadcastBridge stamps onto Meshtastic RX before
# fanning it out over LXMF ("[meshtastic ch{channel}:{sender}] {text}",
# MeshtasticReemitConfig.strip_pattern). It is NOT in the invariant list
# above because that list is the "already bridged, never re-bridge"
# vocabulary shared with mesh_bridge and the re-emit leg, and the re-emit
# leg STRIPS this tag rather than dropping on it.
MESH_WIRE_TAG_PREFIX = "[meshtastic ch"

# Prefixes that mean "this content has ALREADY been on the Meshtastic side",
# checked on the RNS→Mesh leg so a message is never put back on the radio it
# came from.
#
# ⚠️ Live-caught 2026-09-18, ~1h after the radio-less RNS→Mesh leg was
# repaired on meshanchor-server: 11 of its first 20 bridges were real ch2
# user traffic coming straight back out onto ch2. The cycle is
#   ch2 RX -> moc MeshtasticBroadcastBridge -> LXMF fan-out ->
#   subscriber's _process_rns_to_mesh -> egress -> moc ch2
# and it needs a box that BOTH subscribes to another box's Meshtastic
# fan-out AND can transmit on that same channel. Only a radio-less gateway
# with meshtastic_egress does both, which is why MeshForge never saw it
# (moc: 0 of 300 RNS→Mesh bridges carried the tag over 7 days).
#
# DERIVED from ECHO_LOOP_INVARIANT_PREFIXES, never re-spelled: the shared
# tags must not drift between the legs that check them (honest_failure_modes
# #5 — and a guard written on one leg and not its symmetric twin is exactly
# how this leg went unguarded while meshtastic_reemit_bridge's 3b comment
# already described the loop it would form).
#
# ⚠️ Dropping "[MC:" here does NOT break MeshCore->Meshtastic. That path
# runs meshcore_bridge_mixin -> send_to_meshtastic DIRECTLY and never
# reaches _process_rns_to_mesh; a "[MC:"-tagged body arriving over LXMF is a
# second copy of something already bridged.
RNS_TO_MESH_ECHO_PREFIXES = tuple(ECHO_LOOP_INVARIANT_PREFIXES) + (
    MESH_WIRE_TAG_PREFIX,
)


# =============================================================================
# CONFIGURATION VALIDATION — moved to gateway/config_validators.py
# (1,500-line rule code-motion; this module stays the import hub, so
# every name below remains importable from gateway.config unchanged.)
# =============================================================================

from .config_validators import (  # noqa: F401 — re-exports
    ConfigValidationError,
    validate_baud_rate,
    validate_bridge_mode,
    validate_channel,
    validate_channel_list,
    validate_data_speed,
    validate_dedup_window,
    validate_direction,
    validate_hop_limit,
    validate_hostname_config,
    validate_log_level,
    validate_meshcore_connection,
    validate_port,
    validate_position_precision,
    validate_regex,
    validate_update_interval,
)

@dataclass
class MeshtasticConfig:
    """Meshtastic connection configuration"""
    # When False, the gateway never starts a Meshtastic handler. Use this
    # on MeshCore-primary or RNS-only NOCs where meshtasticd is intentionally
    # absent — otherwise the handler retries TCP every 30s and spams logs.
    enabled: bool = True
    host: str = "localhost"
    port: int = 4403
    channel: int = 0  # Primary channel for gateway messages
    use_mqtt: bool = False
    mqtt_topic: str = ""
    # MQTT connection settings (used when use_mqtt=True)
    mqtt_broker: str = "localhost"
    mqtt_port: int = 1883
    mqtt_channel: str = "LongFast"
    mqtt_region: str = "US"
    # HTTP port for protobuf TX (meshtasticd web server). meshtasticd
    # serves its web API on 9443 (see /etc/meshtasticd/config.yaml and
    # MeshForge Issue #58 — a :443 webserver override is a forbidden
    # config shape). 443 was a wrong default that shipped in rendered
    # fleet configs; load() migrates it (see _migrate_stale_http_port).
    http_port: int = 9443
    # TLS for that HTTP TX (#151 item 6): None = auto — plain HTTP on port
    # 80 (a WiFi node's own web server), TLS on every other port (the
    # meshtasticd 9443 shape). Set true/false to override.
    http_tls: Optional[bool] = None
    # LoRa preset identifier (for documentation/display)
    # Values: LONG_FAST, LONG_SLOW, MEDIUM_FAST, MEDIUM_SLOW,
    #         SHORT_FAST, SHORT_SLOW, SHORT_TURBO
    preset: str = ""
    # Friendly name for this connection
    name: str = "primary"
    # Mesh injection mode for cross-bridge traffic forwarded onto THIS radio:
    #   "toradio"  (default) — HTTP /api/v1/toradio; `from` becomes the local
    #              radio, so :9443 never shows it as incoming (self-TX).
    #   "downlink" — publish a true-origin protobuf MQTT downlink so meshtasticd
    #              attributes it to the real source node and the web client
    #              renders it (see gateway/mqtt_downlink_inject.py). Requires
    #              downlink_psk; falls back to toradio on any failure.
    injection_mode: str = "toradio"
    # Channel PSK (base64) used to encrypt downlink envelopes. MUST match the
    # radio's channel PSK. Operator-specific secret — source at runtime / keep
    # out of committed configs (security rules MF014/MF015). Empty disables
    # downlink injection (falls back to toradio).
    downlink_psk: str = ""
    # Extra base64 channel PSKs the gateway uses to DECRYPT the /e/
    # ServiceEnvelope topic when consuming ROUTING_APP ACKs (#74, ported from
    # MeshForge). The default LongFast key + downlink_psk are tried
    # automatically; add the PSK of the channel directed downlinks go out on
    # here when it isn't either of those. Operator-specific secrets — same
    # MF014/MF015 rules as downlink_psk. Empty = default key (+ downlink_psk).
    channel_keys: List[str] = field(default_factory=list)



    def tls_for_port(self, port: int) -> bool:
        """Whether HTTP TX to ``port`` uses TLS (``http_tls`` wins; else
        plain on 80 only)."""
        if self.http_tls is not None:
            return bool(self.http_tls)
        return int(port) != 80

@dataclass
class MeshtasticBridgeConfig:
    """
    Configuration for Meshtastic-to-Meshtastic preset bridging.

    Bridges two separate Meshtastic networks with different LoRa presets.
    Requires two radios/meshtasticd instances, one for each preset.

    Use case: Bridge a LONG_FAST rural mesh with a SHORT_TURBO local mesh.
    """
    enabled: bool = False

    # Primary interface (usually LONG_FAST for wider coverage)
    primary: MeshtasticConfig = field(default_factory=lambda: MeshtasticConfig(
        host="localhost",
        port=4403,
        preset="LONG_FAST",
        name="longfast"
    ))

    # Secondary interface (usually SHORT_TURBO for local high-speed)
    secondary: MeshtasticConfig = field(default_factory=lambda: MeshtasticConfig(
        host="localhost",
        port=4404,  # Different port for second meshtasticd
        preset="SHORT_TURBO",
        name="shortturbo"
    ))

    # Bridging direction
    # "bidirectional" - Forward messages both ways
    # "primary_to_secondary" - Only forward from primary to secondary
    # "secondary_to_primary" - Only forward from secondary to primary
    direction: str = "bidirectional"

    # Channel allow-list (Meshtastic channel indexes 0-7). When non-empty,
    # only text received on these channel indexes is bridged — applies to
    # BOTH directions and ALL connection types. Empty = bridge all channels
    # (backward compatible). Forwards preserve channel index, so the
    # allow-listed indexes should carry the same channel (name + PSK) on
    # both radios.
    channels: List[int] = field(default_factory=list)

    # Message filtering
    # Forward only messages matching these patterns (empty = all)
    message_filter: str = ""
    # Exclude messages matching these patterns
    exclude_filter: str = ""

    # Duplicate suppression (seconds)
    # Prevent message loops by not re-forwarding recently seen messages
    dedup_window_sec: int = 60

    # Add prefix to forwarded messages. The default uses the "[Mesh:" tag from
    # ECHO_LOOP_INVARIANT_PREFIXES so that NO gateway — this one or an LXMF
    # peer sharing an RF segment — ever re-bridges a mesh_bridge forward. An
    # untagged prefix re-opens the cross-gateway echo-amplification loop (moc,
    # 2026-06-03). Placeholders: {source_preset}, {source_id} (last 4 chars).
    add_prefix: bool = True
    prefix_format: str = "[Mesh:{source_preset}] "


@dataclass
class MQTTBridgeConfig:
    """
    MQTT configuration for gateway bridge transport.

    meshtasticd publishes mesh packets to MQTT natively. The gateway
    subscribes to receive mesh traffic without holding a TCP connection.

    This is the zero-interference path: meshtasticd simultaneously
    serves the web client on :9443, accepts TCP on :4403, AND publishes
    to MQTT. These are independent subsystems.

    Requires:
        - MQTT broker running (apt install mosquitto)
        - meshtasticd mqtt.enabled=true, mqtt.json_enabled=true
    """
    broker: str = "localhost"
    port: int = 1883
    use_tls: bool = False
    username: str = ""
    password: str = ""
    # Topic structure: {root_topic}/{region}/2/json/{channel}/{node_id}
    root_topic: str = "msh"
    region: str = "US"
    channel: str = "LongFast"
    # JSON mode (recommended - human-readable, no protobuf dependency)
    json_enabled: bool = True


@dataclass
class MeshCoreConfig:
    """
    MeshCore companion radio configuration.

    Unlike Meshtastic (which uses meshtasticd as a daemon), MeshAnchor connects
    directly to the MeshCore companion radio via meshcore_py. Three connection
    methods are supported:

      serial  — USB cable to companion radio (most common for gateway setups)
      tcp     — Network connection to a companion radio running WiFi firmware,
                or to a serial-to-TCP bridge (e.g. ser2net)
      ble     — Bluetooth LE (config ready; pending meshcore_py BLE transport)

    Requires: pip install meshcore (Python 3.10+)
    Hardware: MeshCore companion radio (RAK4631, Heltec V3, T-Deck, etc.)
    """
    enabled: bool = True  # MeshCore is primary in MeshAnchor

    # Connection settings — choose one of: serial | tcp | ble
    device_path: str = "/dev/ttyUSB0"    # Serial: USB device path
    baud_rate: int = 115200              # Serial: baud rate
    connection_type: str = "serial"       # serial | tcp | ble
    tcp_host: str = ""                   # TCP: hostname or IP
    tcp_port: int = 4000                 # TCP: port (meshcore-cli default 5000)

    # Message handling
    auto_fetch_messages: bool = True      # Start auto message fetching on connect
    bridge_channels: bool = True          # Bridge channel (broadcast) messages
    bridge_dms: bool = True               # NOT READ: DMs stay DMs (declared
                                          # 2026-10-07) — kept so old configs load
    # Inbound source-SLOT allowlist (2026-09-18): which MeshCore channel slots
    # may bridge INTO the other meshes. None = every slot except Public(0).
    # [] = bridge nothing (DM-only). Env MESHANCHOR_MESHCORE_BRIDGE_CHANNELS
    # overrides. Keyed by the wire's channel_idx, never by a name in the text.
    bridge_source_channels: Optional[List[int]] = None

    # Directed-DM reply leg (prototype 2026-08-28). Bridged content shaped
    # "@<contact> <text>" (from Meshtastic or RNS) is delivered as a MeshCore
    # DM to the matching contact instead of the bridge_target_channel
    # broadcast, and the DM's path ACK is fed back to the originating mesh
    # as a "[MC:reply] ..." notice (syn/ack across the bridge). Lets the
    # Meshtastic side answer MeshCore public-channel traffic deliberately
    # without ever broadcasting onto MeshCore Public. See
    # gateway/meshcore_dm_reply.py for the doctrine.
    dm_replies_enabled: bool = True

    # Peers the DM reply leg should be able to reach (adv_names or pubkey
    # prefixes). MeshCore public-channel senders are never stored as radio
    # contacts automatically, and a DM needs the stored pubkey — so a listed
    # peer's advert, when heard, is captured as a contact by the daemon
    # (meshcore_contact_capture_mixin.py). Policy-in-config, not firmware
    # state: the contact DB repopulates from real adverts on any rebuilt
    # box, and grows only with declared intent (2026-08-29). Empty = inert.
    repliable_contacts: list = field(default_factory=list)

    # Contacts that are OURS (adv_names or pubkey prefixes), for the TUI
    # contacts pane (roadmap 1b). Same matching contract as
    # repliable_contacts. Policy-in-config, not firmware state: the radio's
    # table cannot tell our own nodes from a stranger's, so ownership is a
    # thing the operator DECLARES and the pane RENDERS against — which is
    # also what lets an absence be a row instead of silence. A declared
    # contact missing from the table is shown as ABSENT rather than simply
    # not appearing. Empty = inert (nothing marked, no absences claimed).
    our_contacts: list = field(default_factory=list)

    # CS-1 MeshCore observer (2026-11-18): every companion RX_LOG_DATA packet
    # -> meshcoretomqtt shape on meshcore/<IATA>/<own key>/packets at the LOCAL
    # broker (127.0.0.1:1883), for our CoreScope. OFF by default; the IATA is
    # declared per box (empty = every packet refused as bad_iata, loudly).
    # Outward legs (community instances) are a later, separate switch.
    observer_enabled: bool = False
    observer_iata: str = ""

    # The outward leg: the same packets to ONE community CoreScope, on its own
    # publish-only client (gateway/meshcore_feed.py). OFF by default; the login
    # is in its own 0600 file, never here.
    feed_enabled: bool = False
    feed_host: str = ""
    feed_port: int = 1883
    feed_tls: bool = False

    # Testing
    simulation_mode: bool = False         # Run without hardware (fake events)

    # Polling fallback for CHANNEL_MSG_RECV event bug (meshcore_py #1232)
    channel_poll_interval_sec: int = 5

    # Periodic advert heartbeat — meshcore_py only exposes one-shot
    # send_advert(); without a host-driven heartbeat the NOC's name +
    # coords + pubkey age out of every neighbor's contact-share TTL and
    # portable nodes can't `share_contact` to introduce others. The
    # daemon fires send_advert(flood=False) every N seconds. 0 disables
    # the heartbeat (one-shot adverts via /radio/advert still work).
    # Default 600s (10 min) — high enough to stay inside common
    # contact-freshness windows, low enough to avoid airtime hogging
    # at LoRa data rates.
    advert_heartbeat_sec: int = 600
    # Use flood=True on the heartbeat. Off by default because flood
    # adverts re-radiate across every repeater on the channel; only
    # turn it on for sparse/long-range NOC topologies where the gateway
    # genuinely needs to be heard everywhere on the mesh.
    advert_heartbeat_flood: bool = False

    # ── Cross-protocol bridge target channel ──
    #
    # MeshCore slot that cross-protocol broadcasts (Meshtastic→MeshCore,
    # RNS→MeshCore via the generic bridge path) land on. -1 = unset; the
    # bridge will DROP cargo rather than silently broadcast to slot 0
    # (Public). Operators must set this explicitly — usually 1 for the
    # "meshanchor" private channel. See channel-0 Public leak follow-up
    # (2026-05-20): the original code defaulted `send_to_meshcore`'s
    # ``channel`` kwarg to 0, so every cross-protocol broadcast leaked
    # to Public. The cargo-on-Public behaviour is never the right
    # default; the privacy class matches the DM-drop fix from #35.
    bridge_target_channel: int = -1

    # ── Session 3 (config-ownership): operator's desired radio state ──
    #
    # ``region`` + ``preset`` is the high-level handle — pick a row in
    # ``utils.meshcore_config.PRESETS`` and apply_desired_config maps it
    # to (freq, bw, sf, cr). The desired_* overrides take precedence when
    # set, so an operator can deviate from a preset without redefining
    # the table.
    region: str = ""                  # e.g. "US915", "EU868", "EU433", "KR920"
    preset: str = ""                  # e.g. "default_lf", "medium_fast"
    desired_freq_mhz: Optional[float] = None
    desired_bw_khz: Optional[float] = None
    desired_sf: Optional[int] = None
    desired_cr: Optional[int] = None
    desired_tx_power_dbm: Optional[int] = None
    # List of {idx, name, secret?} dicts — pushed via set_radio_channel.
    desired_channels: List[Dict[str, Any]] = field(default_factory=list)
    # Off by default — operator must opt in before MeshAnchor pushes config
    # to the radio at connect. Avoids surprising the operator the first time
    # they upgrade past the addition of these fields.
    apply_desired_on_connect: bool = False
    # Off by default, same contract as above: the radio clock is always
    # MEASURED (gateway.meshcore_clock); it is WRITTEN at connect only when
    # this is true AND the host is NTP-synced AND the radio is skewed.
    sync_clock_on_connect: bool = False

    def __post_init__(self) -> None:
        # Radio-WRITE opt-ins accept a real JSON boolean only. A hand-typed
        # "false" is truthy and used to opt the radio in (review 2026-10-31
        # F1); anything that is not True/False refuses, loudly.
        # observer_enabled joins them (CS-1 review r1 LOW-4): off is the
        # outward-safe side, so a non-bool can never switch the observer on.
        # The refusal is also KEPT (D5, Fable r2 L2) so a status surface can
        # say "off because the config said 'true'" rather than reading like
        # intent. A plain attribute, not a dataclass field: asdict()/save()
        # never writes it back into gateway.json.
        self._config_errors: Dict[str, str] = {}
        for flag in ("apply_desired_on_connect", "sync_clock_on_connect",
                     "observer_enabled", "feed_enabled", "feed_tls"):
            val = getattr(self, flag)
            if not isinstance(val, bool):
                msg = (f"gateway.json meshcore.{flag}={val!r} is not a JSON boolean "
                       "(true/false, unquoted) — treating as false (off)")
                logging.getLogger(__name__).error(msg)
                self._config_errors[flag] = msg
                setattr(self, flag, False)
        if "feed_tls" in self._config_errors:
            # A later save writes the False above as if it were meant. Off with
            # it, so an intended-TLS feed can never come back in clear.
            self.feed_enabled = False


@dataclass
class RNSConfig:
    """Reticulum Network Stack configuration"""
    config_dir: str = ""  # Empty = default ~/.reticulum
    identity_name: str = "meshanchor_gateway"
    announce_interval: int = 300  # seconds
    propagation_node: str = ""  # Optional propagation node address
    # Hex hash (legacy) OR a list of hex hashes (multi-recipient — the gateway
    # broadcasts the same mesh message to each LXMF destination). Use the list
    # form when multiple LXMF inboxes (e.g. NomadNet operators) want the bridged
    # feed. Ported from MeshForge (lead repo) — keep the str|list shape compatible.
    default_lxmf_destination: Any = ""  # str or list[str] of hex hashes
    # Dual-path dedup (mirror of MeshForge 1494e8f/f02ad82). On a box whose
    # LOCAL mesh_bridge also carries the same RF traffic, a peer gateway's
    # Mesh→RNS relay arrives back here and goes out as a SECOND copy of
    # content the mesh_bridge already transmitted seconds earlier (and vice
    # versa — the dedup is symmetric, whichever path transmits first wins).
    # Suppression happens ONLY on a RecentRfTxRegistry hit — unconditional
    # suppression would lose messages (MeshForge live trace: ~40% of relayed
    # events arrived ONLY via RNS). Default off (canary-first). DMs are
    # never suppressed.
    dual_path_dedup_enabled: bool = False
    dual_path_dedup_window_sec: int = 60    # registry hit window (seconds)
    # Honest Meshtastic delivery confirmation (#74, ported from MeshForge
    # 204da9e). When True, directed downlinks (DMs to a specific mesh node) are
    # sent wantAck=True and the gateway consumes the recipient's ROUTING_APP
    # ACK/NAK, recording the real CONFIRMED / DROPPED(reason) terminal state in
    # delivery_counters — so Meshtastic joins the confirmable set instead of the
    # "Sent (not guaranteed)" ceiling (#16). In mqtt_bridge mode the ACK is
    # decoded from the encrypted /e/ ServiceEnvelope MQTT topic
    # (utils.meshtastic_se_crypto), staying within MQTT — NO fromradio read
    # (#17/#75 preserved). Confirms only DMs whose recipient ACK the radio HEARS
    # on a channel it can decrypt; needs the cryptography + meshtastic-protobuf
    # deps (the handler warns at startup if absent). Default False (observe-first).
    meshtastic_ack_consumption_enabled: bool = False
    ack_pending_ttl_sec: int = 600          # forget an un-acked DM after ~10 min
    ack_pending_max: int = 1024             # in-flight DM cap, oldest-evicted
    # RNS→MeshCore ingress policy (port of MeshForge's RNS→RF policy,
    # 2026-10-15). LXMF source hashes (str | list, 32 hex) allowed to be
    # bridged onto our radios. Empty = OPEN (every sender bridged — today's
    # behaviour). With a list, `bridge_source_policy` decides what an UNLISTED
    # sender gets: "observe" (bridged, but witnessed + ledgered — the soak that
    # proves the list is complete) or "enforce" (refused: not bridged, not
    # re-emitted). MeshAnchor has no peer_gateway_destinations: a MeshForge
    # gateway relaying here is listed like any sender. See
    # gateway/rns_ingress_policy.py (byte-identical with MeshForge).
    bridge_source_identities: Any = ""
    bridge_source_policy: str = "observe"

    def get_bridge_source_identities(self) -> List[str]:
        """``bridge_source_identities`` normalized to lowercase 32-hex list;
        malformed entries are dropped (validate() names them)."""
        from .rns_ingress_policy import normalize_hashes
        return normalize_hashes(self.bridge_source_identities)

    def get_lxmf_destinations(self) -> List[str]:
        """Return default_lxmf_destination normalized to a list of non-empty hex strings."""
        raw = self.default_lxmf_destination
        if isinstance(raw, str):
            return [raw] if raw else []
        if isinstance(raw, (list, tuple)):
            return [d for d in raw if isinstance(d, str) and d]
        return []

    def get_retention_pins(self) -> List[str]:
        """Hashes the node tracker must never evict on age alone.

        Every identity this gateway is CONFIGURED to depend on: the
        propagation node and the default LXMF destinations. These can
        legitimately go quiet for longer than the announce-space TTL, and
        dropping one turns lxmf_propagation_node_dark's STALE verdict into
        UNHEARD — which reads as "wrong or truncated hash", a config error
        that did not happen.

        MeshForge's twin also pins peer_gateway_destinations; MeshAnchor's
        RNSConfig has no such field, so there is nothing to pin from. Add it
        here if that field is ever ported, rather than inventing it now.
        """
        pins = list(self.get_lxmf_destinations())
        if isinstance(self.propagation_node, str) and self.propagation_node:
            pins.append(self.propagation_node)
        return [p.strip().lower() for p in pins if isinstance(p, str) and p.strip()]


@dataclass
class LXMFBroadcastConfig:
    """LXMF broadcast bridge — fan-out MeshCore channels as LXMF DMs.

    A separate LXMF identity announces over RNS; subscribers DM the
    identity ("subscribe" / "unsubscribe") and receive every MeshCore
    channel message on the allowlisted channels as an LXMF DM. Loop
    prevention: this is RX-only fan-out — no reverse path back into
    MeshCore yet.
    """
    enabled: bool = False
    # MeshCore channels to fan out (0=Public, 1=meshanchor, ...)
    channels: List[int] = field(default_factory=lambda: [0, 1])
    # Display name shown to NomadNet users in announces
    display_name: str = "MeshAnchor Broadcast"
    # Re-announce period (seconds). 0 disables periodic announce.
    announce_interval_sec: int = 600
    # Outbound message format. Available fields: channel, sender, text.
    prefix_format: str = "[ch{channel}:{sender}] {text}"
    # If True, any LXMF source that announces is auto-subscribed.
    # Default False — subscription is opt-in via "subscribe" DM.
    autosubscribe: bool = False
    # Optional override paths. Empty = default under ~/.config/meshanchor/.
    identity_file: str = ""
    db_file: str = ""

    # Issue #66 first-caller opt-in: when True, every broadcast fan-out
    # registers ONE pending-ack record with the parent bridge's substrate
    # and the first subscriber whose LXMF receipt confirms delivery causes
    # a synthetic [delivered:<id>] to be emitted back to the originating
    # MeshCore device. Default False — operator opts in deliberately on a
    # gateway box for the first end-to-end smoke. See [[sync-ack-gateway-arc]]
    # and project_issue_66_first_caller_2026_05_18.md.
    ack_required: bool = False


@dataclass
class MeshtasticReemitConfig:
    """LXMF → MeshCore re-emit bridge.

    Closes the Meshtastic→MeshCore asymmetry left open by the 2026-05-18
    MeshtasticBroadcastBridge (which delivers Meshtastic broadcasts as LXMF
    DMs to subscribed peers like meshanchor-server). The DM lands in the
    gateway's primary LXMRouter and gets stored in messages.db but
    previously did not re-broadcast onto the MeshCore "meshanchor" channel.

    This re-emit bridge listens on the gateway's existing LXMF RX hook,
    filters by source identity (only DMs from known MeshtasticBroadcastBridge
    identities trigger re-emit), strips the wire prefix, and dispatches the
    body to the active MeshCoreHandler on the configured channel.
    """
    enabled: bool = False
    # Hex identity hashes of known MeshtasticBroadcastBridge instances
    # whose DMs should trigger re-emit. Anything from any other LXMF
    # source is ignored — no auto-trust. moc's and moc3's identities at
    # time of writing: 32ee84c3e0d18def4dee1ab39c02db2a,
    # aaa2365f799cc28aa7697df943096074.
    source_identities: List[str] = field(default_factory=list)
    # MeshCore channel slot to re-emit on (0 = Public).
    target_channel: int = 0
    # Regex applied to the start of the LXMF body. Default matches the
    # MeshtasticBroadcastBridge.prefix_format default
    # "[meshtastic ch{channel}:{sender}] {text}".
    strip_pattern: str = r"^\[meshtastic ch(?P<channel>\d+):(?P<sender>[^\]]+)\]\s*"
    # How to format the re-emitted body. Fields: sender, text, channel.
    # Defaults to the same convention as _process_mesh_to_rns so MeshCore
    # users see consistent provenance.
    output_format: str = "[Mesh:{sender}] {text}"
    # Optional map of orig-Meshtastic-sender token → display label, applied
    # to {sender} before output_format renders. Lets operators label
    # well-known nodes (a bot, a beacon) so MeshCore readers see meaningful
    # provenance instead of a node id. Keys are matched case-insensitively
    # against the stripped sender token (e.g. "!abcd1234"); values replace
    # it verbatim. Node ids are operator-specific, so this lives in
    # gateway.json — never hardcode one here (MF014).
    sender_labels: Dict[str, str] = field(default_factory=dict)
    # Content prefixes that should NEVER be re-emitted — Issue #66 synth
    # ACKs round-trip through LoRa and lose their in-process flag, so a
    # text-level guard at the bridge entry is the right layer. Checked
    # against the RAW LXMF content (before wire-prefix strip).
    drop_prefixes: List[str] = field(default_factory=lambda: [
        "[delivered:", "[timeout:", "[failed:",
    ])
    # Content prefixes checked AFTER strip — catches nested-bridge
    # loops where the wire-prefixed content wraps a message that itself
    # came from another bridge (e.g. a MeshCore broadcast that
    # round-tripped through LXMF fan-out → Meshtastic ch2 → back through
    # MeshtasticBroadcastBridge on a peer gateway). Without this guard,
    # the re-emit puts MeshCore-origin content back onto MeshCore,
    # forming a runaway feedback loop. Field-detected 2026-05-18.
    # "[MC:" is the MeshCore->Meshtastic egress prefix (see meshcore_bridge_mixin
    # _process_meshcore_to_bridge). A MeshCore broadcast egressed to Meshtastic and
    # round-tripped back via LXMF must NOT be re-emitted onto MeshCore (echo loop).
    # Extended 2026-05-25: ANY leading bridge tag means the content already
    # took a detour and came back = echo. "[RNS:" = MeshForge RNS→Mesh
    # injection; "[ch0:"/"[ch1:" = LXMFBroadcast fan-out tags; "[Mesh:" = this
    # re-emit bridge's OWN output_format prefix (closes its self-echo loop).
    # Mirrors MeshForge's is_already_bridged loop-guard (commit b01d8af).
    nested_drop_prefixes: List[str] = field(default_factory=lambda: [
        "[MeshCore]", "[MC:", "[RNS:", "[ch0:", "[ch1:", "[Mesh:",
    ])


@dataclass
class MeshtasticEgressConfig:
    """Remote Meshtastic TX egress (for gateways with no local radio).

    When the gateway has no local meshtasticd (e.g. meshanchor-server),
    outbound Meshtastic sends are routed to a peer meshtasticd's HTTP API
    via send_text_direct (PUT /api/v1/toradio). TX-only — never reads
    fromradio. Closes the MeshCore->Meshtastic reverse leg by injecting
    onto a peer gateway's channel (e.g. moc 'meshforge', channel_index 2).
    """
    enabled: bool = False
    host: str = ""
    port: int = 9443
    tls: bool = True
    channel_index: int = 0
    # Request delivery ACK on egressed broadcasts. On a channel broadcast
    # this engages meshtasticd's implicit-ACK retransmission (the peer radio
    # rebroadcasts up to 3× until it hears the packet relayed), which the
    # bot-reply path already relies on. Default True because this egress
    # exists to deliver commands to a remote bot over a lossy LongFast hop
    # (e.g. moc→Borg); flip to False to save airtime if reliability matters
    # less than channel utilization.
    want_ack: bool = True


@dataclass
class RoutingRule:
    """Message routing rule between networks"""
    name: str
    enabled: bool = True
    direction: str = "bidirectional"  # "rns_to_mesh", "mesh_to_rns", "bidirectional"
    source_filter: str = ""  # Regex for source address filtering
    dest_filter: str = ""  # Regex for destination filtering
    message_filter: str = ""  # Regex for message content filtering
    transform: str = ""  # Optional message transformation
    priority: int = 0


@dataclass
class TelemetryConfig:
    """Telemetry sharing configuration"""
    share_position: bool = True
    share_battery: bool = True
    share_environment: bool = True
    position_precision: int = 5  # Decimal places for lat/lon
    update_interval: int = 60  # seconds


@dataclass
class GatewayConfig:
    """Complete gateway configuration"""
    enabled: bool = False
    auto_start: bool = False

    # Bridge mode: "mqtt_bridge", "message_bridge", "mesh_bridge",
    #              "meshcore_bridge", or "tri_bridge"
    # - mqtt_bridge: MQTT-based bridge (recommended - zero interference with web client)
    # - message_bridge: TCP-based message bridge (legacy - blocks web client)
    # - rns_transport: REMOVED 2026-10-01 — refused at startup; RNS over LoRa
    #   is an RNodeInterface in rnsd
    # - mesh_bridge: Bridges two Meshtastic networks with different presets
    # - meshcore_bridge: MeshCore ↔ Meshtastic/RNS bridge via companion radio
    # - tri_bridge: All three protocols (Meshtastic + MeshCore + RNS)
    bridge_mode: str = "meshcore_bridge"  # MeshCore-primary default

    # Network configurations
    meshtastic: MeshtasticConfig = field(default_factory=MeshtasticConfig)
    rns: RNSConfig = field(default_factory=RNSConfig)

    # MQTT bridge transport (used when bridge_mode="mqtt_bridge")
    mqtt_bridge: MQTTBridgeConfig = field(default_factory=MQTTBridgeConfig)

    # Removed RNS-over-Meshtastic transport (2026-10-01). MA is mode-based:
    # bridge_mode="rns_transport" is refused at startup (bridge_cli), and an
    # old ``rns_transport`` section is IGNORED on load and NEVER written back.
    # Until 2026-10-02 save() re-serialised all 11 dead keys into every
    # gateway.json on every save, so the removed feature kept regenerating in
    # each user's file (port of MeshForge's fix; MF additionally refuses
    # enabled=true because MF's bridge_cli always read that key — MA's never
    # did, so MA keeps its existing behaviour).

    # Meshtastic-to-Meshtastic bridge (used when bridge_mode="mesh_bridge")
    # Bridges different LoRa presets (e.g., LONG_FAST <> SHORT_TURBO)
    mesh_bridge: MeshtasticBridgeConfig = field(default_factory=MeshtasticBridgeConfig)

    # MeshCore companion radio (used when bridge_mode="meshcore_bridge" or "tri_bridge")
    meshcore: MeshCoreConfig = field(default_factory=MeshCoreConfig)

    # LXMF broadcast bridge plug-in — opt-in MeshCore→LXMF fan-out
    lxmf_broadcast: LXMFBroadcastConfig = field(default_factory=LXMFBroadcastConfig)

    # LXMF→MeshCore re-emit bridge plug-in — opt-in inbound LXMF DM
    # from known MeshtasticBroadcastBridge identities re-broadcast on
    # a MeshCore channel. Closes the Meshtastic→MeshCore asymmetry.
    meshtastic_reemit: MeshtasticReemitConfig = field(
        default_factory=MeshtasticReemitConfig
    )

    # Remote Meshtastic TX egress — opt-in. When enabled, MeshCore/RNS->Meshtastic
    # sends go to a peer meshtasticd HTTP API (send_text_direct) instead of a local
    # radio. Closes the reverse leg on radio-less gateways (e.g. meshanchor-server).
    meshtastic_egress: MeshtasticEgressConfig = field(
        default_factory=MeshtasticEgressConfig
    )

    # Routing (used when bridge_mode="message_bridge")
    routing_rules: List[RoutingRule] = field(default_factory=list)
    default_route: str = "bidirectional"

    # Telemetry
    telemetry: TelemetryConfig = field(default_factory=TelemetryConfig)

    # Logging
    log_level: str = "INFO"
    log_messages: bool = True

    # WebSocket (port 5001) for real-time UI push.
    # Default False: meshanchor-map.service is the canonical :5001 owner.
    # When the gateway runs in the same systemd graph as meshanchor-map,
    # enabling this here causes EADDRINUSE — second-to-bind loses. Flip
    # True only when the gateway runs without meshanchor-map (standalone
    # daemon profile), accepting that gateway events emitted via
    # event_bus stay in-process and can't reach map-served clients.
    enable_websocket: bool = False

    # Dual-radio failover (requires two meshtasticd instances)
    failover_enabled: bool = False
    failover_utilization_threshold: float = 25.0   # % channel utilization trigger
    failover_utilization_duration: int = 30         # Seconds sustained above threshold
    failover_recovery_threshold: float = 15.0      # % utilization for switchback
    failover_recovery_duration: int = 60            # Seconds stable below threshold
    failover_health_poll_interval: float = 5.0     # Seconds between health checks

    # Service watchdog — auto-restart crashed meshtasticd (requires failover_enabled)
    failover_watchdog_enabled: bool = True          # Enable service watchdog
    failover_restart_after_failures: int = 5        # Poll failures before restart attempt
    failover_max_restarts_per_hour: int = 3         # Prevent restart loops
    failover_restart_cooldown: int = 60             # Seconds between restart attempts
    failover_primary_service: str = "meshtasticd"   # systemd service name (primary)
    failover_secondary_service: str = "meshtasticd-alt"  # systemd service name (secondary)

    # Cross-gateway failover (requires MQTT broker)
    gateway_heartbeat_enabled: bool = False
    gateway_heartbeat_broker: str = "localhost"
    gateway_heartbeat_port: int = 1883
    gateway_heartbeat_interval: float = 15.0        # Seconds between heartbeats
    gateway_heartbeat_missed_threshold: int = 4     # Misses before declaring peer dead
    gateway_role: str = "primary"                   # "primary" or "secondary"
    gateway_id: str = ""                            # Auto-generated from hostname if empty

    # TX load balancing (requires two meshtasticd instances)
    # Uses tx_utilization (our TX contribution) instead of channel_utilization
    # (identical on same-channel radios). Splits outbound traffic across two
    # radios to keep each radio's TX duty cycle below firmware throttle limits.
    load_balancer_enabled: bool = False
    load_balancer_tx_threshold: float = 10.0       # % TX airtime to start splitting
    load_balancer_tx_max: float = 20.0             # % TX airtime for full offload
    load_balancer_health_poll_interval: float = 5.0  # Seconds between health checks
    load_balancer_recovery_margin: float = 2.0     # Hysteresis margin for IDLE recovery

    # AI Diagnostics
    ai_diagnostics_enabled: bool = False
    snr_analysis: bool = True
    anomaly_detection: bool = False

    @classmethod
    def get_config_path(cls) -> Path:
        """Get the configuration file path"""
        config_dir = get_real_user_home() / ".config" / "meshanchor"
        config_dir.mkdir(parents=True, exist_ok=True)
        return config_dir / "gateway.json"

    _migrate_stale_http_port = staticmethod(migrate_stale_http_port)

    @staticmethod
    def _coerce_sender_labels(raw: Any) -> Dict[str, str]:
        """Validate the reemit sender_labels mapping from gateway.json.

        A mis-typed value (list, string, null) must not silently become an
        empty mapping that LOOKS like "no labels configured" while the
        operator believes labels are on — warn loudly and drop it
        (honest_failure_modes #3). Keys lowercase to match the bridge's
        case-insensitive sender comparison.
        """
        if raw is None:
            return {}
        if not isinstance(raw, dict):
            logger.warning(
                "meshtastic_reemit.sender_labels must be an object of "
                "{sender: label}; got %s — ignoring it",
                type(raw).__name__)
            return {}
        return {str(k).lower(): str(v) for k, v in raw.items()}

    @classmethod
    def load(cls) -> 'GatewayConfig':
        """Load configuration from file"""
        config_path = cls.get_config_path()

        if not config_path.exists():
            logger.info(f"No gateway config found, using defaults")
            return cls()

        try:
            with open(config_path, 'r') as f:
                data = json.load(f)
            check_schema_version(data)

            if isinstance(data.get('rns_transport'), dict):
                logger.debug("gateway.json: removed rns_transport section ignored;"
                             " dropped on the next save")

            # Handle MeshtasticBridgeConfig (has nested MeshtasticConfig objects)
            mesh_bridge_data = data.get('mesh_bridge', {})
            mesh_bridge = MeshtasticBridgeConfig(
                enabled=mesh_bridge_data.get('enabled', False),
                primary=MeshtasticConfig(**cls._migrate_stale_http_port(mesh_bridge_data.get('primary', {}))) if mesh_bridge_data.get('primary') else MeshtasticConfig(port=4403, preset="LONG_FAST", name="longfast"),
                secondary=MeshtasticConfig(**cls._migrate_stale_http_port(mesh_bridge_data.get('secondary', {}))) if mesh_bridge_data.get('secondary') else MeshtasticConfig(port=4404, preset="SHORT_TURBO", name="shortturbo"),
                direction=mesh_bridge_data.get('direction', 'bidirectional'),
                channels=mesh_bridge_data.get('channels', []) or [],
                message_filter=mesh_bridge_data.get('message_filter', ''),
                exclude_filter=mesh_bridge_data.get('exclude_filter', ''),
                dedup_window_sec=mesh_bridge_data.get('dedup_window_sec', 60),
                add_prefix=mesh_bridge_data.get('add_prefix', True),
                prefix_format=mesh_bridge_data.get('prefix_format', '[Mesh:{source_preset}] '),
            )

            # Handle MQTTBridgeConfig
            mqtt_bridge_data = data.get('mqtt_bridge', {})
            mqtt_bridge = MQTTBridgeConfig(**mqtt_bridge_data) if mqtt_bridge_data else MQTTBridgeConfig()

            # Handle MeshCoreConfig
            meshcore_data = data.get('meshcore', {})
            meshcore = MeshCoreConfig(**meshcore_data) if meshcore_data else MeshCoreConfig()

            # Handle LXMFBroadcastConfig (channels list — explicit copy avoids
            # the default_factory empty-list aliasing trap)
            lxmf_broadcast_data = data.get('lxmf_broadcast', {}) or {}
            lxmf_broadcast = LXMFBroadcastConfig(
                enabled=lxmf_broadcast_data.get('enabled', False),
                channels=list(lxmf_broadcast_data.get('channels', [0, 1])),
                display_name=lxmf_broadcast_data.get('display_name', 'MeshAnchor Broadcast'),
                announce_interval_sec=lxmf_broadcast_data.get('announce_interval_sec', 600),
                prefix_format=lxmf_broadcast_data.get('prefix_format', '[ch{channel}:{sender}] {text}'),
                autosubscribe=lxmf_broadcast_data.get('autosubscribe', False),
                identity_file=lxmf_broadcast_data.get('identity_file', ''),
                db_file=lxmf_broadcast_data.get('db_file', ''),
                ack_required=lxmf_broadcast_data.get('ack_required', False),
            )

            # Handle MeshtasticReemitConfig (list fields — explicit copy).
            reemit_data = data.get('meshtastic_reemit', {}) or {}
            default_drop_prefixes = ["[delivered:", "[timeout:", "[failed:"]
            # Echo-loop invariant: content already carrying a bridge tag has
            # round-tripped, so re-emitting it onto MeshCore is NEVER correct
            # (it bounces back to the original sender — the p4 self-echo,
            # 2026-05-26). These prefixes are force-unioned below regardless
            # of operator config: a narrow `nested_drop_prefixes` override in
            # gateway.json must not be able to resurrect the echo loop (the
            # exact config-drift that caused it). Operators may ADD prefixes,
            # never remove these. Mirrors MeshForge is_already_bridged (b01d8af).
            # The tag set is the module-level ECHO_LOOP_INVARIANT_PREFIXES SSOT.
            nested = list(reemit_data.get(
                'nested_drop_prefixes', ECHO_LOOP_INVARIANT_PREFIXES
            ))
            for _p in ECHO_LOOP_INVARIANT_PREFIXES:
                if _p not in nested:
                    nested.append(_p)
            meshtastic_reemit = MeshtasticReemitConfig(
                enabled=reemit_data.get('enabled', False),
                source_identities=[
                    str(s).lower()
                    for s in reemit_data.get('source_identities', [])
                ],
                target_channel=int(reemit_data.get('target_channel', 0)),
                strip_pattern=reemit_data.get(
                    'strip_pattern',
                    r"^\[meshtastic ch(?P<channel>\d+):(?P<sender>[^\]]+)\]\s*",
                ),
                output_format=reemit_data.get(
                    'output_format', "[Mesh:{sender}] {text}"
                ),
                drop_prefixes=list(reemit_data.get(
                    'drop_prefixes', default_drop_prefixes
                )),
                nested_drop_prefixes=nested,
                sender_labels=cls._coerce_sender_labels(
                    reemit_data.get('sender_labels')
                ),
            )

            # Reconstruct nested dataclasses
            config = cls(
                enabled=data.get('enabled', False),
                auto_start=data.get('auto_start', False),
                bridge_mode=data.get('bridge_mode', 'mqtt_bridge'),
                meshtastic=MeshtasticConfig(
                    **cls._migrate_stale_http_port(data.get('meshtastic', {}))),
                rns=RNSConfig(**data.get('rns', {})),
                mqtt_bridge=mqtt_bridge,
                mesh_bridge=mesh_bridge,
                meshcore=meshcore,
                lxmf_broadcast=lxmf_broadcast,
                meshtastic_reemit=meshtastic_reemit,
                meshtastic_egress=MeshtasticEgressConfig(**data.get('meshtastic_egress', {})),
                routing_rules=[RoutingRule(**r) for r in data.get('routing_rules', [])],
                default_route=data.get('default_route', 'bidirectional'),
                telemetry=TelemetryConfig(**data.get('telemetry', {})),
                log_level=data.get('log_level', 'INFO'),
                log_messages=data.get('log_messages', True),
                ai_diagnostics_enabled=data.get('ai_diagnostics_enabled', False),
                snr_analysis=data.get('snr_analysis', True),
                anomaly_detection=data.get('anomaly_detection', False),
            )

            logger.info(f"Loaded gateway config from {config_path}")
            return config

        except Exception as e:
            # Defaults, but MARKED: the next save() used to write them over
            # the operator's file (TUI audit finding 3; MeshForge 06e06c7c).
            logger.error(f"Failed to load gateway config: {e}")
            cfg = cls()
            cfg._load_error = f"{type(e).__name__}: {e}"
            return cfg

    @property
    def load_error(self) -> Optional[str]:
        """Why load() fell back to defaults (None for a missing file)."""
        return getattr(self, "_load_error", None)

    def save(self, replace_unreadable: bool = False) -> bool:
        """Save atomically, keeping the file's owner/mode. REFUSES when this
        object came from a FAILED load of an existing file (it would write
        defaults over it); ``replace_unreadable=True`` resets deliberately,
        keeping the old file as ``gateway.json.unreadable-<ts>``."""
        config_path = self.get_config_path()

        if self.load_error and config_path.exists():
            if not replace_unreadable:
                logger.error("REFUSING to save %s: it came from a FAILED load (%s)"
                             " — defaults would replace it", config_path, self.load_error)
                return False
            keep = config_path.with_name(f"{config_path.name}.unreadable-{int(time.time())}")
            try:
                shutil.copy2(config_path, keep)
            except OSError as e:
                logger.error("Reset aborted: could not keep %s (%s)", keep, e)
                return False

        if config_path.exists() and not keep_pre_migration_copy(config_path):
            return False

        try:
            # Convert MeshtasticBridgeConfig manually (has nested dataclasses)
            mesh_bridge_data = {
                'enabled': self.mesh_bridge.enabled,
                'primary': asdict(self.mesh_bridge.primary),
                'secondary': asdict(self.mesh_bridge.secondary),
                'direction': self.mesh_bridge.direction,
                'channels': self.mesh_bridge.channels,
                'message_filter': self.mesh_bridge.message_filter,
                'exclude_filter': self.mesh_bridge.exclude_filter,
                'dedup_window_sec': self.mesh_bridge.dedup_window_sec,
                'add_prefix': self.mesh_bridge.add_prefix,
                'prefix_format': self.mesh_bridge.prefix_format,
            }

            # Convert to dict with nested dataclasses
            data = {
                'schema_version': CONFIG_SCHEMA_VERSION,
                'enabled': self.enabled,
                'auto_start': self.auto_start,
                'bridge_mode': self.bridge_mode,
                'meshtastic': asdict(self.meshtastic),
                'rns': asdict(self.rns),
                'mqtt_bridge': asdict(self.mqtt_bridge),
                'mesh_bridge': mesh_bridge_data,
                'meshcore': asdict(self.meshcore),
                'lxmf_broadcast': asdict(self.lxmf_broadcast),
                'meshtastic_reemit': asdict(self.meshtastic_reemit),
                'meshtastic_egress': asdict(self.meshtastic_egress),
                'routing_rules': [asdict(r) for r in self.routing_rules],
                'default_route': self.default_route,
                'telemetry': asdict(self.telemetry),
                'log_level': self.log_level,
                'log_messages': self.log_messages,
                'ai_diagnostics_enabled': self.ai_diagnostics_enabled,
                'snr_analysis': self.snr_analysis,
                'anomaly_detection': self.anomaly_detection,
            }

            atomic_write_text_preserving(config_path, json.dumps(data, indent=2))
            self._load_error = None

            logger.info(f"Saved gateway config to {config_path}")
            return True

        except Exception as e:
            logger.error(f"Failed to save gateway config: {e}")
            return False

    def add_routing_rule(self, rule: RoutingRule):
        """Add a routing rule"""
        self.routing_rules.append(rule)
        self.routing_rules.sort(key=lambda r: r.priority, reverse=True)

    def remove_routing_rule(self, name: str):
        """Remove a routing rule by name"""
        self.routing_rules = [r for r in self.routing_rules if r.name != name]

    def get_default_rules(self) -> List[RoutingRule]:
        """Get default routing rules"""
        return [
            RoutingRule(
                name="broadcast_mesh_to_rns",
                direction="mesh_to_rns",
                source_filter="",
                dest_filter="^!ffffffff$",  # Broadcast address
                message_filter="",
                priority=10,
            ),
            RoutingRule(
                name="broadcast_rns_to_mesh",
                direction="rns_to_mesh",
                source_filter="",
                dest_filter="",
                message_filter="",
                priority=10,
            ),
            RoutingRule(
                name="direct_messages",
                direction="bidirectional",
                source_filter="",
                dest_filter="^!(?!ffffffff)",  # Non-broadcast
                message_filter="",
                priority=5,
            ),
        ]

    def validate(self) -> Tuple[bool, List[ConfigValidationError]]:
        """
        Validate the entire configuration.

        Returns:
            Tuple of (is_valid, list_of_errors)
            is_valid is False only if there are severity="error" issues
        """
        errors: List[ConfigValidationError] = []

        # Validate bridge mode
        err = validate_bridge_mode(self.bridge_mode, "bridge_mode")
        if err:
            errors.append(err)

        # Validate meshtastic config
        err = validate_port(self.meshtastic.port, "meshtastic.port")
        if err:
            errors.append(err)

        err = validate_channel(self.meshtastic.channel, "meshtastic.channel")
        if err:
            errors.append(err)

        # Validate meshtastic MQTT sub-config when enabled
        if self.meshtastic.use_mqtt:
            err = validate_port(self.meshtastic.mqtt_port, "meshtastic.mqtt_port")
            if err:
                errors.append(err)

        # Validate log level
        err = validate_log_level(self.log_level, "log_level")
        if err:
            errors.append(err)

        # Validate telemetry config
        err = validate_position_precision(
            self.telemetry.position_precision, "telemetry.position_precision")
        if err:
            errors.append(err)

        err = validate_update_interval(
            self.telemetry.update_interval, "telemetry.update_interval")
        if err:
            errors.append(err)

        # rns_transport.* is no longer validated: the transport was removed
        # 2026-10-01 and its section only parses (bridge_mode / enabled are
        # refused elsewhere with RNS_TRANSPORT_REMOVED).

        # Validate mesh bridge config. Composable-bridges model: mesh_bridge
        # can be enabled alongside another bridge_mode (e.g. mqtt_bridge +
        # mesh_bridge on a dual-radio gateway), so gate on enabled OR the
        # legacy mode selector.
        if self.bridge_mode == "mesh_bridge" or self.mesh_bridge.enabled:
            err = validate_port(self.mesh_bridge.primary.port, "mesh_bridge.primary.port")
            if err:
                errors.append(err)

            err = validate_port(self.mesh_bridge.secondary.port, "mesh_bridge.secondary.port")
            if err:
                errors.append(err)

            # Check for same port (would conflict)
            if self.mesh_bridge.primary.port == self.mesh_bridge.secondary.port:
                errors.append(ConfigValidationError(
                    "mesh_bridge",
                    f"Primary and secondary cannot use same port ({self.mesh_bridge.primary.port})"
                ))

            err = validate_direction(self.mesh_bridge.direction, "mesh_bridge.direction")
            if err:
                errors.append(err)

            err = validate_dedup_window(self.mesh_bridge.dedup_window_sec, "mesh_bridge.dedup_window_sec")
            if err:
                errors.append(err)

            # Validate message filters
            err = validate_regex(self.mesh_bridge.message_filter, "mesh_bridge.message_filter")
            if err:
                errors.append(err)

            err = validate_regex(self.mesh_bridge.exclude_filter, "mesh_bridge.exclude_filter")
            if err:
                errors.append(err)

            # Validate channel allow-list
            errors.extend(validate_channel_list(
                self.mesh_bridge.channels, "mesh_bridge.channels"))

            # Validate injection mode on each leg
            for _leg_name, _leg in (("primary", self.mesh_bridge.primary),
                                    ("secondary", self.mesh_bridge.secondary)):
                mode = (_leg.injection_mode or "toradio").lower()
                if mode not in ("toradio", "downlink"):
                    errors.append(ConfigValidationError(
                        f"mesh_bridge.{_leg_name}.injection_mode",
                        f"Must be 'toradio' or 'downlink', got {_leg.injection_mode!r}"))
                elif mode == "downlink" and not _leg.downlink_psk:
                    errors.append(ConfigValidationError(
                        f"mesh_bridge.{_leg_name}.injection_mode",
                        "injection_mode='downlink' requires downlink_psk (channel "
                        "PSK, base64). Set it or use 'toradio'.",
                        severity="warning"))

            # Echo-loop tag check: an untagged prefix_format means other
            # gateways (and our own re-emit handler) won't recognize the
            # forward as bridged content and will re-bridge it — the
            # cross-gateway amplification loop. Warning, not error: a truly
            # standalone two-radio bridge with no RNS/MeshCore anywhere has no
            # loop path.
            if self.mesh_bridge.add_prefix:
                try:
                    rendered = self.mesh_bridge.prefix_format.format(
                        source_preset="X", source_id="0000")
                    if not rendered.lstrip().startswith(
                            tuple(ECHO_LOOP_INVARIANT_PREFIXES)):
                        errors.append(ConfigValidationError(
                            "mesh_bridge.prefix_format",
                            f"Prefix {self.mesh_bridge.prefix_format!r} is not a "
                            "recognized bridge tag — other gateways will re-bridge "
                            "forwarded messages (echo-amplification risk). Use a "
                            "'[Mesh:'-prefixed format, e.g. '[Mesh:{source_preset}] '.",
                            severity="warning"))
                except (KeyError, IndexError, ValueError) as e:
                    errors.append(ConfigValidationError(
                        "mesh_bridge.prefix_format",
                        f"Invalid prefix template: {e}"))

        # Mode-specific: mqtt_bridge
        if self.bridge_mode == "mqtt_bridge":
            err = validate_port(self.mqtt_bridge.port, "mqtt_bridge.port")
            if err:
                errors.append(err)

            err = validate_hostname_config(
                self.mqtt_bridge.broker, "mqtt_bridge.broker")
            if err:
                errors.append(err)

        # Mode-specific: meshcore_bridge or tri_bridge
        if self.bridge_mode in ("meshcore_bridge", "tri_bridge"):
            err = validate_meshcore_connection(
                self.meshcore.connection_type, "meshcore.connection_type")
            if err:
                errors.append(err)

            if self.meshcore.connection_type == "tcp":
                err = validate_port(self.meshcore.tcp_port, "meshcore.tcp_port")
                if err:
                    errors.append(err)

            if self.meshcore.connection_type == "serial":
                err = validate_baud_rate(
                    self.meshcore.baud_rate, "meshcore.baud_rate")
                if err:
                    errors.append(err)

        # Validate routing rules
        for i, rule in enumerate(self.routing_rules):
            prefix = f"routing_rules[{i}]"

            err = validate_direction(rule.direction, f"{prefix}.direction")
            if err:
                errors.append(err)

            err = validate_regex(rule.source_filter, f"{prefix}.source_filter")
            if err:
                errors.append(err)

            err = validate_regex(rule.dest_filter, f"{prefix}.dest_filter")
            if err:
                errors.append(err)

            err = validate_regex(rule.message_filter, f"{prefix}.message_filter")
            if err:
                errors.append(err)

        # Check for duplicate rule names
        rule_names = [r.name for r in self.routing_rules]
        seen = set()
        for name in rule_names:
            if name in seen:
                errors.append(ConfigValidationError(
                    "routing_rules",
                    f"Duplicate rule name: '{name}'"
                ))
            seen.add(name)

        # RNS→MeshCore ingress policy: a typo in the one list that guards the
        # radios must be NAMED, never silently dropped into "open" (MF twin).
        try:
            from .rns_ingress_policy import (
                DECLARABLE_POLICIES, malformed_hashes, normalize_hashes)
            raw_ids = self.rns.bridge_source_identities
            if raw_ids not in ("", None) and not isinstance(raw_ids, (str, list, tuple)):
                errors.append(ConfigValidationError(
                    "rns.bridge_source_identities",
                    f"must be a list of 32-hex LXMF hashes (or one string), "
                    f"got {type(raw_ids).__name__} — treated as EMPTY, i.e. "
                    f"RNS→MeshCore ingress is OPEN", severity="warning"))
            for bad in malformed_hashes(raw_ids):
                errors.append(ConfigValidationError(
                    "rns.bridge_source_identities",
                    f"{bad} is not a 32-hex LXMF hash — dropped from the list",
                    severity="warning"))
            pol = (self.rns.bridge_source_policy or "").strip().lower()
            if pol == "enforce" and not normalize_hashes(raw_ids):
                errors.append(ConfigValidationError(
                    "rns.bridge_source_policy",
                    "'enforce' declared but bridge_source_identities is empty "
                    "— the effective policy is OPEN (every RNS sender bridged)",
                    severity="warning"))
            if normalize_hashes(raw_ids) and pol not in DECLARABLE_POLICIES:
                errors.append(ConfigValidationError(
                    "rns.bridge_source_policy",
                    f"{self.rns.bridge_source_policy!r} is not one of "
                    f"{', '.join(DECLARABLE_POLICIES)} — 'observe' is in force",
                    severity="warning"))
        except Exception as e:  # noqa: BLE001 — validation must not crash load
            errors.append(ConfigValidationError(
                "rns.bridge_source_identities", f"could not be checked: {e}",
                severity="warning"))

        # Config drift detection: check if gateway's RNS config path
        # matches what rnsd is actually using
        if _HAS_CONFIG_DRIFT:
            try:
                drift_errors = _validate_gateway_rns_config(self)
                errors.extend(drift_errors)
            except Exception as e:
                logger.debug("Config drift check failed: %s", e)

        # Determine if valid (only errors count, not warnings/info)
        err = validate_default_route(self.default_route, "default_route")
        if err:
            errors.append(err)

        is_valid = not any(e.severity == "error" for e in errors)

        return is_valid, errors

    def validate_and_log(self) -> bool:
        """Validate config and log any issues. Returns True if valid."""
        is_valid, errors = self.validate()

        for err in errors:
            if err.severity == "error":
                logger.error(str(err))
            elif err.severity == "warning":
                logger.warning(str(err))
            else:
                logger.info(str(err))

        return is_valid

    # =========================================================================
    # CONFIGURATION TEMPLATES
    # Pre-configured setups for common use cases
    # =========================================================================

    @classmethod
    def template_mqtt_bridge(cls, broker: str = "localhost",
                              region: str = "US",
                              channel: str = "LongFast") -> 'GatewayConfig':
        """
        MQTT-based bridge between Meshtastic and RNS (RECOMMENDED).

        Zero interference with meshtasticd web client. Uses MQTT for
        receiving mesh traffic and meshtastic CLI for sending.

        Use case: Bridge Meshtastic <-> RNS without blocking web client
        Requirements:
            - mosquitto running on localhost:1883
            - meshtasticd with mqtt.enabled=true, mqtt.json_enabled=true
            - rnsd running (user systemd service)

        Args:
            broker: MQTT broker address
            region: LoRa region code (US, EU_868, etc.)
            channel: Meshtastic channel name
        """
        config = cls()
        config.enabled = True
        config.bridge_mode = "mqtt_bridge"
        config.mqtt_bridge.broker = broker
        config.mqtt_bridge.region = region
        config.mqtt_bridge.channel = channel
        config.mqtt_bridge.json_enabled = True
        config.default_route = "bidirectional"
        config.routing_rules = config.get_default_rules()
        return config

    @classmethod
    def template_basic_bridge(cls) -> 'GatewayConfig':
        """
        Basic message bridge between Meshtastic and RNS (LEGACY).

        WARNING: Uses TCP connection that blocks meshtasticd web client.
        Prefer template_mqtt_bridge() instead.

        Use case: Simple bidirectional message forwarding
        Requirements: meshtasticd running on localhost:4403, rnsd running
        """
        config = cls()
        config.enabled = True
        config.bridge_mode = "message_bridge"
        config.meshtastic.host = "localhost"
        config.meshtastic.port = 4403
        config.default_route = "bidirectional"
        config.routing_rules = config.get_default_rules()
        return config


    @classmethod
    def template_dual_preset_bridge(cls,
                                     primary_port: int = 4403,
                                     secondary_port: int = 4404,
                                     primary_preset: str = "LONG_FAST",
                                     secondary_preset: str = "SHORT_TURBO") -> 'GatewayConfig':
        """
        Bridge two Meshtastic networks with different LoRa presets.

        Use case: Connect a long-range mesh to a high-speed local mesh
        Requirements: Two meshtasticd instances on different ports

        Args:
            primary_port: Port for primary (usually long-range) meshtasticd
            secondary_port: Port for secondary (usually fast) meshtasticd
            primary_preset: LoRa preset for primary network
            secondary_preset: LoRa preset for secondary network
        """
        config = cls()
        config.enabled = True
        config.bridge_mode = "mesh_bridge"
        config.mesh_bridge.enabled = True
        config.mesh_bridge.primary = MeshtasticConfig(
            host="localhost",
            port=primary_port,
            preset=primary_preset,
            name="longrange"
        )
        config.mesh_bridge.secondary = MeshtasticConfig(
            host="localhost",
            port=secondary_port,
            preset=secondary_preset,
            name="highspeed"
        )
        config.mesh_bridge.direction = "bidirectional"
        config.mesh_bridge.dedup_window_sec = 60
        config.mesh_bridge.add_prefix = True
        return config

    @classmethod
    def template_mqtt_monitor(cls, mqtt_topic: str = "msh/+/json/+") -> 'GatewayConfig':
        """
        Meshtastic MQTT monitoring (receive-only, no radio needed).

        Use case: Monitor a Meshtastic network via public MQTT
        Requirements: Network connection to MQTT broker

        Args:
            mqtt_topic: MQTT topic pattern to subscribe
        """
        config = cls()
        config.enabled = True
        config.bridge_mode = "message_bridge"
        config.meshtastic.use_mqtt = True
        config.meshtastic.mqtt_topic = mqtt_topic
        config.default_route = "mesh_to_rns"  # Receive only
        return config

    @classmethod
    def template_relay_node(cls) -> 'GatewayConfig':
        """
        Relay node configuration (optimized for forwarding).

        Use case: Dedicated relay/repeater node
        Requirements: meshtasticd with radio
        """
        config = cls()
        config.enabled = True
        config.bridge_mode = "message_bridge"
        config.meshtastic.host = "localhost"
        config.meshtastic.port = 4403
        config.default_route = "bidirectional"
        config.telemetry.share_position = True
        config.telemetry.share_battery = True
        config.telemetry.update_interval = 300  # Less frequent for relay
        config.log_messages = True
        config.ai_diagnostics_enabled = True
        config.snr_analysis = True
        return config

    @classmethod
    def get_available_templates(cls) -> Dict[str, str]:
        """Get list of available configuration templates with descriptions."""
        return {
            "mqtt_bridge": "MQTT-based Meshtastic <-> RNS bridge (RECOMMENDED, zero interference)",
            "basic_bridge": "TCP-based Meshtastic <-> RNS bridge (legacy, blocks web client)",
            "dual_preset_bridge": "Bridge two Meshtastic networks with different presets",
            "mqtt_monitor": "Monitor Meshtastic network via MQTT (no radio needed)",
            "relay_node": "Dedicated relay/repeater node configuration",
        }

    @classmethod
    def from_template(cls, template_name: str, **kwargs) -> Optional['GatewayConfig']:
        """
        Create a configuration from a template name.

        Args:
            template_name: One of the template names from get_available_templates()
            **kwargs: Optional overrides for template parameters

        Returns:
            GatewayConfig or None if template not found
        """
        templates = {
            "mqtt_bridge": cls.template_mqtt_bridge,
            "basic_bridge": cls.template_basic_bridge,
            "dual_preset_bridge": cls.template_dual_preset_bridge,
            "mqtt_monitor": cls.template_mqtt_monitor,
            "relay_node": cls.template_relay_node,
        }

        factory = templates.get(template_name)
        if factory:
            try:
                return factory(**kwargs)
            except TypeError:
                # kwargs not supported by this template
                return factory()
        return None
