"""
MeshCore Bridge Mixin - MeshCore-specific message bridging logic.

Extracted from rns_bridge.py to reduce file size per CLAUDE.md guidelines.
Provides _process_meshcore_to_bridge and _process_bridge_to_meshcore methods
that route messages between MeshCore and other networks (Meshtastic, RNS).

Expects on the host class (RNSMeshtasticBridge) beyond its handlers:
``self._leg_source(msg)`` from BridgeSendMixin — the one BIC-2 leg
derivation every send path uses (slice 2b); a host without it would lose
every bridge→MeshCore send to the swallow in _process_bridge_to_meshcore.
"""

import logging
import time
from queue import Full
from typing import Optional

from .base_handler import is_already_bridged
import gateway.bridge_trace as bridge_trace
from .bridge_health import SubsystemState, MessageOrigin
from .dm_notice_router import DmNoticeRouterMixin, requester_relay
from .meshcore_dm_reply import (
    DirectedReply,
    RecentTextDedup,
    notice_name,
    parse_directed_reply,
)
from utils.radio_send import SendUnknown
from .node_address_refusal import KEY_HERE_NOW_TEXT, NodeAddressRefusalMixin

logger = logging.getLogger(__name__)

# One WARNING per window for a fan-out loss; DEBUG after (twin of
# _meshcore_ingress.INGRESS_FULL_WARN_WINDOW_S).
FANOUT_WARN_WINDOW_S = 300.0

_NOT_RADIO = "came over the internet; MeshCore carries radio traffic only"

# MeshCore-origin bridge markers. Content carrying any of these (possibly
# nested after a wire prefix) originated on MeshCore and must never be
# re-injected onto MeshCore (split-horizon — see _process_*_to_meshcore).
# "[MC:" = MeshCore→Meshtastic egress; "[ch0:"/"[ch1:" = LXMFBroadcast
# fan-out tags; "[MeshCore]" = legacy marker. Kept in sync with the
# echo-loop invariant documented in gateway/config.py.
_MESHCORE_ORIGIN_MARKERS = ("[MC:", "[ch0:", "[ch1:", "[MeshCore]")

# Fleet lab-plumbing wire shapes (MF src/lab/_lab_common.py): tracer PINGs
# and their echo ACKs, incl. gateway_rt_canary's hourly
# "ACK seq=<unix_ts> orig=canary-mesh". Machine traffic whose verdict lives
# in queue rows and cron_verdict — never meant for a channel humans read.
# Optional leading [..] wire tags are allowed before the shape.
import re as _re
_LAB_WIRE_RE = _re.compile(
    r'^(?:\[[^\[\]]{1,60}\]\s+){0,4}(?:PING|ACK)\s+seq=\d+\s+(?:from|orig)=')


def private_to_channel(msg, directed_replies: bool = True) -> bool:
    """True when ``msg`` is PRIVATE content that a MeshCore channel send
    would publish (bridge matrix F2, 2026-10-16).

    Private = a Meshtastic-origin DM (``is_broadcast`` False), or a
    ``@contact`` directed reply from any origin while that leg is enabled
    (``directed_replies`` = ``meshcore.dm_replies_enabled``; with the leg
    off, ``@x`` is ordinary channel text — the kill switch; from RNS it was
    already refused, node_address_refusal.py). RNS-origin chatter is NOT
    private here: its BridgedMessage defaults ``is_broadcast=False`` and the
    RNS→MC channel leg is the bridge's purpose. Consumers: the healthy path
    (after the directed-DM leg, which carries private→private correctly) and
    the disconnect branch, which persists for CHANNEL replay.
    """
    # is_broadcast absent reads as private: fail CLOSED (a dropped broadcast
    # is a counter; a published DM cannot be recalled).
    if (getattr(msg, 'source_network', None) == "meshtastic"
            and not getattr(msg, 'is_broadcast', False)):
        return True
    return (directed_replies
            and parse_directed_reply(getattr(msg, 'content', None)) is not None)


def parse_meshcore_channel_header(content: str):
    """Split a MeshCore channel broadcast's baked-in header from its body.

    MeshCore channel broadcast text arrives as ``"<sender name>: <text>"``
    (the sending node's adv_name; e.g. node "meshanchor p4" sends
    ``"meshanchor p4: wx"``). The gateway sees it *inside* ``content``
    because ``source_address`` is empty for channel broadcasts (so the
    bridge would otherwise label them ``[MC:unknown]`` and leave the header
    in the body). Example: ``"meshanchor p4: wx"`` → ``("p4", "wx")``.

    ⚠️ 2026-09-18: the header does NOT name a channel. It was read as
    ``"<channel> <sender>"`` for months and a two-word node name was split
    into a phantom channel + sender; the real slot is ``channel_idx`` on the
    event (``metadata['channel']``). The label lift below keeps its long-
    standing behaviour (last header token) pending a decision on carrying
    the whole name; it is a provenance LABEL, never a channel identity.

    Splitting on the FIRST ``": "`` keeps a ``:`` inside the body intact
    (URLs, clock times, ``"hey all: listen"``). Returns ``("", content)``
    unchanged when no header separator is present, so unprefixed text falls
    through to the caller's default labelling.

    Phase 2 (2026-05-24): lifting the bare command to index 0 is what lets
    the meshing-around bot (``explicitCmd=True``, only acts on index 0)
    actually trigger on commands bridged in from the MeshCore channel.
    """
    _, sender, body = _split_meshcore_channel_header(content)
    if not sender:
        return "", content
    return sender, body


def _split_meshcore_channel_header(content: str):
    """The ONE split behind the header lift: ``(name_prefix, label, body)``.

    Returns ``("", "", content)`` when no ``": "`` header is present.
    ``label`` is the LAST whitespace token of the header; ``name_prefix`` is
    everything before it. ⚠️ The header is the sending node's NAME, not
    ``"<channel> <sender>"`` — ``name_prefix`` is NOT a channel (2026-09-18;
    a text-derived "[ch:<name_prefix>]" tag mislabelled Public traffic as
    the private channel). Channel identity comes from ``channel_idx`` on the
    event, never from text. ``meshcore_handler._parse_meshcore_channel_text``
    still splits this header the old way for the oracle's name gate; that
    gate is owed a move to the slot index.
    """
    sep = ": "
    idx = content.find(sep)
    if idx <= 0:
        return "", "", content
    header = content[:idx]
    body = content[idx + len(sep):]
    tokens = header.split()
    sender = tokens[-1] if tokens else ""
    channel = " ".join(tokens[:-1]) if len(tokens) > 1 else ""
    if not sender or not body:
        return "", "", content
    return channel, sender, body


class MeshCoreBridgeMixin(NodeAddressRefusalMixin, DmNoticeRouterMixin):
    """Mixin providing MeshCore-specific bridge processing methods.

    Expects the following attributes on the host class:
    - self._meshcore_handler: MeshCoreHandler instance (or None)
    - self.health: BridgeHealthMonitor
    - self.stats: dict with stats counters
    - self._stats_lock: threading.Lock
    - self.config: GatewayConfig
    - self.send_to_meshtastic(): method
    - self.send_to_rns(): method
    - self._notify_message(): method
    - self._requeue_failed_message(): method
    """

    def _meshcore_loop(self):
        """Main loop for MeshCore connection - delegates to handler."""
        if self._meshcore_handler:
            self._meshcore_handler.run_loop()

    def send_to_meshcore(self, message: str, destination: str = None,
                         channel: int = -1,
                         reply_ctx: Optional[dict] = None,
                         *, source: Optional[str] = None) -> bool:
        """Send a message to MeshCore network.

        Args:
            message: Text content to send
            destination: Destination address (None for broadcast)
            channel: Channel slot. ``-1`` (sentinel) means the caller did
                not specify a slot — for broadcasts this is REJECTED
                rather than silently routed to slot 0 (Public). DMs
                ignore the channel arg (they go to the contact).
            reply_ctx: directed-DM reply context ({contact, origin}) — when
                set, the handler watches the DM's expected_ack and feeds
                the delivery outcome back as a [MC:reply] notice.
            source: the transport the message came from — names the BIC-2
                leg ``source>meshcore`` (omitted: ``?>meshcore``). Both
                handlers (in-process + supervisor) accept it.

        Returns:
            True if queued successfully, False otherwise.
        """
        if not self._meshcore_handler:
            logger.warning("MeshCore handler not initialized")
            return False
        if destination is None and channel < 0:
            # Privacy-class refusal — channel-0 Public leak follow-up
            # (2026-05-20). The pre-fix kwarg-default routed every
            # unspecified-channel broadcast to slot 0; closing that door
            # at the wrapper too means a future caller that forgets
            # ``channel=`` can never resurrect the leak.
            with self._stats_lock:
                self.stats.setdefault(
                    'meshcore_bridge_default_channel_drop', 0)
                self.stats['meshcore_bridge_default_channel_drop'] += 1
            logger.warning(
                "send_to_meshcore: broadcast with no channel specified; "
                "dropping rather than defaulting to slot 0 (Public). "
                "Caller must pass channel= explicitly."
            )
            return False
        ok = self._hand_to_meshcore(message, destination, channel, reply_ctx,
                                    source)
        if not ok:   # it left no delivery event: say so on the trace
            bridge_trace.mark("failed", "meshcore", source=source,
                              recipient=(bridge_trace.CONTACT if destination
                                         else bridge_trace.BROADCAST),
                              reason="the MeshCore radio did not take it")
        return ok

    def _hand_to_meshcore(self, message, destination, channel, reply_ctx,
                          source) -> bool:
        if reply_ctx is not None:
            # reply_ctx passed only when set. ⚠️ MeshCoreSupervisorHandler's
            # send_text has NO reply_ctx, so on a supervisor box this raises
            # TypeError and the DM reply is lost (pre-existing; queued as the
            # supervisor-path slice). source always: every handler takes it.
            return self._meshcore_handler.send_text(
                message, destination, channel, reply_ctx=reply_ctx,
                source=source)
        return self._meshcore_handler.send_text(message, destination, channel,
                                                source=source)

    def _process_meshcore_to_bridge(self, msg) -> None:
        """Process message from MeshCore → other networks (Meshtastic, RNS).

        MeshCore messages arrive as CanonicalMessage or BridgedMessage.
        Routes to Meshtastic and/or RNS based on routing rules.
        """
        try:
            # 1d Q2: a reply-DM outcome notice goes to its requester ONLY —
            # never MC→Mesh, never the static RNS destinations below
            if 'dm_reply_notice' in (getattr(msg, 'metadata', None) or {}):
                self._route_dm_notice(msg)
                return
            # Extract content — handle both CanonicalMessage and BridgedMessage
            if hasattr(msg, 'source_address'):
                # CanonicalMessage
                src_label = msg.source_address[:8] if msg.source_address else 'unknown'
                content = msg.content
                is_broadcast = msg.is_broadcast
                via_internet = getattr(msg, 'via_internet', False)
            else:
                # BridgedMessage — an unverified LXMF source is a claim
                src_label = msg.source_id[:8] if msg.source_id else 'unknown'
                if (getattr(msg, 'metadata', None) or {}).get('source_verified') is False:
                    src_label = '?' + src_label
                content = msg.content
                is_broadcast = msg.is_broadcast
                via_internet = getattr(msg, 'via_internet', False)

            # MeshCore channel broadcasts bake a "<channel> <sender>: <text>"
            # header into the text (source_address is empty → src_label
            # 'unknown'). Lift the sender out and drop the header so the
            # bridged form is "[MC:<sender>] <text>": the meshing-around bot on
            # the Meshtastic side strips the leading "[...]" bridge tag,
            # leaving a bare command at index 0 so wx/cmd/… actually trigger it
            # (explicitCmd=True only acts on index 0). The "[MC:" prefix is
            # preserved so the LXMF re-emit loop guard (nested_drop_prefixes)
            # still drops echoes. (Phase 2, 2026-05-24.)
            label, body = src_label, content
            if is_broadcast:
                parsed_sender, parsed_body = parse_meshcore_channel_header(content)
                if parsed_sender:
                    label, body = parsed_sender, parsed_body
            # Source-slot disclosure: the INDEX the wire delivered
            # (metadata['channel'], set by from_meshcore from channel_idx).
            # 2026-09-18: this tag was briefly derived from the message TEXT
            # and rendered the SENDER's name prefix ("meshanchor p4: wx" →
            # "[ch:meshanchor]") on Public traffic — the text never named a
            # channel. '?' means the payload named no slot: unknown, never
            # assumed Public.
            _meta = getattr(msg, 'metadata', None) or {}
            _idx = _meta.get('channel') if isinstance(_meta, dict) else None
            ch_tag = f"[ch:{'?' if _idx is None else _idx}]"
            prefix = f"[MC:{label}] "
            bridged_content = prefix + body

            # Route to Meshtastic. Normally gated on a live local radio,
            # but a radio-less gateway can still egress to a peer meshtasticd
            # when meshtastic_egress is configured (send_to_meshtastic handles
            # the remote send_text_direct fallback).
            # This test used to be spelled out here AND (differently, and
            # wrongly) in rns_bridge's RNS→Mesh worker. Both now derive it
            # from one predicate so a third consumer cannot drift a third way.
            dest_list = self.config.rns.get_lxmf_destinations()
            dests = []
            for hex_str in dest_list:
                try:
                    dests.append(bytes.fromhex(hex_str))
                except ValueError:
                    logger.warning(f"Invalid default_lxmf_destination hex: {hex_str!r}")
            bridge_trace.plan("meshtastic", [bridge_trace.BROADCAST])
            bridge_trace.plan("rns", [d.hex() for d in dests])
            if self.meshtastic_path_available():
                try:
                    ok = self.send_to_meshtastic(
                        bridged_content, channel=self.config.meshtastic.channel,
                        source="meshcore")
                except SendUnknown as e:   # SEND-2: the RNS leg still runs
                    logger.warning(f"Bridge MC→Mesh {ch_tag}: {e}")
                    ok = None
                if ok:
                    logger.info(f"Bridge MC→Mesh {ch_tag}: {bridged_content[:50]}...")
                    with self._stats_lock:
                        self.stats.setdefault('messages_meshcore_to_mesh', 0)
                        self.stats['messages_meshcore_to_mesh'] += 1
                    self.health.record_message_sent("meshcore_to_mesh")
                elif ok is False:
                    logger.warning("Failed to bridge MC→Mesh")
                    with self._stats_lock:
                        self.stats['errors'] += 1
                    self.health.record_message_failed("meshcore_to_mesh", requeued=False)
            elif (self.health.get_subsystem_state("meshtastic")
                    == SubsystemState.DISABLED):
                bridge_trace.mark("not_sent", "meshtastic", bridge_trace.BROADCAST,
                                  "no Meshtastic radio is set up here")
            else:
                bridge_trace.mark("failed", "meshtastic", bridge_trace.BROADCAST,
                                  "radio down, not queued")

            # Route to RNS — fan the MeshCore broadcast out to EACH configured
            # default_lxmf_destination. LXMF is point-to-point (no native broadcast),
            # so a bare send_to_rns(content) with no destination always dropped; mirror
            # the Meshtastic Mesh→RNS fan-out (get_lxmf_destinations(), str|list).
            # Ported from MeshForge (lead repo).
            # Single-shot leg (no retry queue): every message that does not go
            # out is COUNTED and said once at WARNING per reason (operator
            # acceptance 2026-10-18) — it used to be a DEBUG line, and an RNS
            # outage skipped the leg with no line at all. For RNS, DISABLED
            # means init FAILED permanently (bridge_health_mixin) — a failure,
            # not an off switch. No configured destination is a deliberate
            # MeshCore-only setup: counted, said once at INFO, not a drop.
            rns_state = self.health.get_subsystem_state("rns")
            if not dest_list and getattr(self.config, 'load_error', None):
                # Defaults after a FAILED gateway.json load: the destinations
                # are unknown, not absent — never "not configured" (review R2).
                self._mc2r_attempted()
                self._mc2r_drop("config_unreadable",
                                f"gateway.json failed to load "
                                f"({self.config.load_error}); destinations unknown")
            elif not dest_list:
                self._mc2r_not_configured()
            elif rns_state == SubsystemState.DISABLED:
                self._mc2r_attempted()
                self._mc2r_drop("rns_failed", "RNS failed to initialize (permanent)")
            elif (rns_state == SubsystemState.DISCONNECTED
                    or not getattr(self, '_connected_rns', False)
                    or getattr(self, '_lxmf_source', None) is None):
                self._mc2r_attempted()
                self._mc2r_drop("rns_down", "RNS is not connected")
            else:
                self._mc2r_attempted()
                sent_count = sum(1 for dh in dests
                                 if self.send_to_rns(bridged_content, dh,
                                                     source="meshcore"))
                if sent_count:
                    if len(dests) > 1:
                        logger.info(f"Bridge MC→RNS {ch_tag}: {sent_count}/{len(dests)} dest(s) — {bridged_content[:50]}...")
                    else:
                        logger.info(f"Bridge MC→RNS {ch_tag}: {bridged_content[:50]}...")
                    with self._stats_lock:
                        self.stats.setdefault('messages_meshcore_to_rns', 0)
                        self.stats['messages_meshcore_to_rns'] += 1
                    self._mc2r_in_flight = False  # delivered: a later raise is not a drop
                    self.health.record_message_sent("meshcore_to_rns")
                elif not dests:
                    self._mc2r_drop("bad_destinations",
                                    "every default_lxmf_destination is invalid hex")
                else:
                    self._mc2r_drop("unreachable",
                                    f"all {len(dests)} RNS destination(s) refused the send")

        except Exception as e:
            logger.error(f"Error bridging MeshCore→Bridge: {e}")
            with self._stats_lock:
                self.stats['errors'] += 1
            if getattr(self, '_mc2r_in_flight', False):
                self._mc2r_drop("error", str(e))
        finally:
            self._mc2r_in_flight = False

    # MC→RNS warning rate limit: one WARNING per reason per window.
    _MC2R_WARN_WINDOW_S = 300.0

    def _mc2r_attempted(self) -> None:
        self._mc2r_in_flight = True
        with self._stats_lock:
            self.stats['meshcore_to_rns_attempted'] = (
                self.stats.get('meshcore_to_rns_attempted', 0) + 1)

    def _mc2r_not_configured(self) -> None:
        bridge_trace.mark("not_sent", "rns", reason="no RNS destination configured")
        with self._stats_lock:
            self.stats['meshcore_to_rns_not_configured'] = (
                self.stats.get('meshcore_to_rns_not_configured', 0) + 1)
        if not getattr(self, '_mc2r_not_configured_said', False):
            self._mc2r_not_configured_said = True
            logger.info("MC→RNS: no default_lxmf_destination configured — "
                        "MeshCore messages are not bridged to RNS (counted in "
                        "meshcore_to_rns_not_configured)")

    def _mc2r_drop(self, reason: str, detail: str) -> None:
        """Count one MeshCore->RNS message that did not go out, by reason;
        WARNING the first time per reason per window, DEBUG after; the health
        monitor's own failed counter is told too (one fact, two consumers)."""
        self._mc2r_in_flight = False
        # "unreachable": each send said so itself. "error": a send may have
        # worked, so a receiver with no verdict reads unknown (the plan).
        if reason not in ("unreachable", "error"):
            bridge_trace.mark("failed", "rns", reason=detail)
        key = f'meshcore_to_rns_dropped_{reason}'
        with self._stats_lock:
            self.stats['meshcore_to_rns_dropped'] = (
                self.stats.get('meshcore_to_rns_dropped', 0) + 1)
            self.stats[key] = self.stats.get(key, 0) + 1
            total = self.stats[key]
        last = getattr(self, '_mc2r_warned_at', None)
        if last is None:
            last = self._mc2r_warned_at = {}
        now = time.monotonic()
        if now - last.get(reason, -1e18) >= self._MC2R_WARN_WINDOW_S:
            last[reason] = now
            logger.warning(f"MC→RNS: message NOT bridged — {detail} "
                           f"({reason}; {total} so far; further ones at DEBUG "
                           f"for {self._MC2R_WARN_WINDOW_S:.0f}s)")
        else:
            logger.debug(f"MC→RNS: not bridged — {reason}")
        try:
            self.health.record_message_failed("meshcore_to_rns", requeued=False)
        except Exception as e:  # noqa: BLE001 — the count above already landed
            logger.debug(f"MC→RNS: health record failed: {e}")

    def _fan_out_to_meshcore(self, msg) -> None:
        """The ONE entry from the bridge loop onto the →MeshCore queue
        (bridge matrix F16, MeshForge lead). Decided on the MeshCore leg's
        own facts — never on what Mesh→RNS decided, so an RNS outage cannot
        starve it:

        - internet / MQTT origin: never a MeshCore attempt (quiet; the same
          filter _process_bridge_to_meshcore applies, run first so the echo
          counter means the same thing on both twins);
        - a bridge-tagged Meshtastic line is already bridged — counted
          (split-horizon in _process_bridge_to_meshcore sees only MeshCore
          markers, so ``[RNS:…]`` used to leave as ``[Mesh:x] [RNS:…]``).
          ⚠️ Trade-off, same as the 10-19 Mesh→RNS guard: "already bridged"
          means bridged to RNS. This box's MeshCore then gets that content
          only via MA-4 (RNS→MeshCore), i.e. only if this box is a
          recipient of the sender's LXMF fan-out — e.g. an MF-6
          ``[Mesh:<preset>]`` forward heard here is no longer re-aired;
        - a full queue is a lost message — counted, WARNING once a window.

        MeshForge's ``can_broadcast`` refusal (F5) is not ported: MeshAnchor
        has outbound slot routing.
        """
        if not self._meshcore_handler:
            return
        if getattr(msg, 'via_internet', False) or \
                getattr(msg, 'origin', None) == MessageOrigin.MQTT:
            # _process_bridge_to_meshcore's filter, applied early
            bridge_trace.mark("not_sent", "meshcore", reason=_NOT_RADIO)
            return
        if getattr(msg, "source_network", None) == "meshtastic" and \
                is_already_bridged(getattr(msg, "content", None)):
            self._fanout_count('meshcore_fanout_echo_suppressed')
            logger.debug("→MeshCore: bridge-tagged Meshtastic line not fanned "
                         "out (already bridged): %r", str(msg.content)[:48])
            bridge_trace.mark("not_sent", "meshcore", reason="already bridged once")
            return
        # Before the hand-off: a copy lost past here must not just vanish.
        bridge_trace.plan("meshcore", [""])
        try:
            self._bridge_to_meshcore_queue.put_nowait(msg)
        except Full:
            total = self._fanout_count('meshcore_fanout_dropped_queue_full')
            bridge_trace.mark("failed", "meshcore", reason="bridge queue full")
            self._fanout_warn('queue_full', f"→MeshCore queue full — message dropped "
                              f"({total} so far)")
            # 1d (review r1 #1): a consumed @-request leaves its row
            self._witness_dm_not_sent(msg, "meshcore queue full")

    def _witness_dm_not_sent(self, msg, reason: str) -> None:
        """An "@contact" request the DM leg consumed (1d Q1) but could not
        run: one closed ``not_sent`` row, so it is never invisible. An
        unverified RNS claim reads as its Q7 refusal. Chatter (no @-shape)
        writes nothing. Never raises."""
        try:
            if not self._consumed_by_dm_leg(msg):
                return
            parsed = parse_directed_reply(getattr(msg, 'content', None))
            label = (getattr(msg, 'source_address', None)
                     or getattr(msg, 'source_id', None) or "unknown")[:8]
            if (getattr(msg, 'source_network', None) == "rns"
                    and (getattr(msg, 'metadata', None) or {}).get(
                        'source_verified') is not True):
                reason = "unverified sender"
                label = "?" + label      # a claim, as the Q7 row shows it (r3 N5)
            refuse = getattr(self._meshcore_handler, 'record_dm_refusal',
                             None)
            if refuse is None:
                return
            claimed = label.startswith("?")
            refuse({"contact": parsed.contact_query,
                    # an unverified sender's own tag is a claim (r4 N4)
                    "origin": label if claimed else (parsed.origin_label
                                                     or label)},
                   "not_sent", reason)
        except Exception as e:  # noqa: BLE001 — witnessed
            logger.warning(f"consumed @-request row not recorded: "
                           f"{type(e).__name__}")

    def _fanout_count(self, key: str) -> int:
        with self._stats_lock:
            self.stats[key] = self.stats.get(key, 0) + 1
            return self.stats[key]

    def _fanout_warn(self, reason: str, what: str) -> None:
        """WARNING once per window PER REASON, DEBUG after — a stalled leg must not flood the journal, and one reason's warning
        must not hide another's."""
        now = time.monotonic()
        warned = self.__dict__.setdefault('_fanout_warned_at', {})
        last = warned.get(reason)
        if last is None or now - last >= FANOUT_WARN_WINDOW_S:
            warned[reason] = now
            logger.warning(f"{what}; further ones at DEBUG for "
                           f"{FANOUT_WARN_WINDOW_S:.0f}s")
        else:
            logger.debug(what)

    def _process_bridge_to_meshcore(self, msg) -> None:
        """Process message from other networks → MeshCore.

        Handles text truncation to MeshCore's ~160 byte limit.
        Filters internet-originated messages (MeshCore is pure radio).
        """
        try:
            # Check internet origin filter — MeshCore is pure radio
            if hasattr(msg, 'via_internet') and msg.via_internet:
                logger.debug("Dropping internet-origin message destined for MeshCore")
                bridge_trace.mark("not_sent", "meshcore", reason=_NOT_RADIO)
                return
            if hasattr(msg, 'origin') and msg.origin == MessageOrigin.MQTT:
                logger.debug("Dropping MQTT-origin message destined for MeshCore")
                bridge_trace.mark("not_sent", "meshcore", reason=_NOT_RADIO)
                return

            # Extract content
            if hasattr(msg, 'source_address'):
                src_net = msg.source_network
                src_label = msg.source_address[:8] if msg.source_address else 'unknown'
                content = msg.content
            else:
                src_net = msg.source_network
                src_label = msg.source_id[:8] if msg.source_id else 'unknown'
                if (getattr(msg, 'metadata', None) or {}).get('source_verified') is False:
                    src_label = '?' + src_label   # an unverified LXMF claim
                content = msg.content

            net_prefix = "Mesh" if src_net == "meshtastic" else "RNS"

            # Split-horizon echo guard (p4 self-echo, 2026-05-26). Content
            # carrying a MeshCore-origin marker ORIGINATED on MeshCore and
            # round-tripped back via Meshtastic/RNS; re-injecting it onto
            # MeshCore bounces it to the original sender (who, being on the
            # channel, sees their own message returned tagged [RNS:..] —
            # 2-3x, once per relaying gateway). Other nodes are unaffected,
            # so this is purely the originator's echo. Markers may be nested
            # after a wire prefix (e.g. "[meshtastic ch2:!x] [MC:p4] hi"),
            # so we substring-search rather than startswith. Genuine
            # Meshtastic/RNS-origin forward delivery carries no MeshCore
            # marker and is unaffected. Sibling of the meshtastic_reemit
            # nested_drop guard; mirrors MeshForge is_already_bridged.
            if any(m in (content or "") for m in _MESHCORE_ORIGIN_MARKERS):
                with self._stats_lock:
                    self.stats.setdefault('meshcore_bridge_echo_loop_drop', 0)
                    self.stats['meshcore_bridge_echo_loop_drop'] += 1
                logger.debug(
                    "Bridge %s→MC: dropping MeshCore-origin content "
                    "(split-horizon echo guard): %r",
                    net_prefix, (content or "")[:60],
                )
                bridge_trace.mark("not_sent", "meshcore", reason="came from MeshCore")
                return

            # Directed-DM reply leg (prototype 2026-08-28; hoisted above the
            # reemit-deferral guard 2026-08-28 after the first field test).
            # "@<contact> <text>" is a deliberate address, not channel
            # chatter: deliver it as a MeshCore DM (which carries a path ACK
            # the handler feeds back as a [MC:reply] notice) instead of any
            # channel broadcast. Must sit AFTER split-horizon (MeshCore-
            # origin echoes never re-enter, DM or otherwise) but BEFORE the
            # reemit deferral — the field test proved the deferral otherwise
            # hands every reemit-owned reply to the reemit bridge, which
            # broadcast it on the bridge channel (the exact miss this leg
            # exists to fix). The reemit bridge carries the matching skip.
            meshcore_cfg = getattr(self.config, 'meshcore', None)
            if getattr(meshcore_cfg, 'dm_replies_enabled', True):
                parsed = parse_directed_reply(content)
                if parsed is not None:
                    # 1d Q7: an RNS claim LXMF did not validate is REFUSED
                    # before any TX — we would DM a contact on a stranger's
                    # say-so, and could not reach them with the notice
                    if (src_net == "rns" and (getattr(msg, 'metadata', None)
                            or {}).get('source_verified') is not True):
                        self._refuse_unverified_dm(parsed, src_label, msg)
                        bridge_trace.mark("not_sent", "meshcore",
                                          bridge_trace.CONTACT, "sender not verified")
                        return
                    self._bridge_dm_reply(parsed, net_prefix, src_label, src_net,
                                          leg_source=self._leg_source(msg),
                                          requester=self._dm_requester(
                                              msg, parsed))
                    return

            # Private never leaves on a channel (bridge matrix F2,
            # 2026-10-16). A Meshtastic DM reaches here because the Mesh→RNS
            # dequeue fans EVERY message onto the MeshCore queue; the
            # directed-DM leg above carries private→private, and anything
            # private still here would be published on the bridge channel.
            if private_to_channel(msg, getattr(meshcore_cfg, 'dm_replies_enabled', True)):
                with self._stats_lock:
                    self.stats.setdefault('meshcore_bridge_private_drop', 0)
                    self.stats['meshcore_bridge_private_drop'] += 1
                logger.warning(
                    "Bridge %s→MC: refusing a PRIVATE message (DM) — it would "
                    "go out on MeshCore channel; not sent", net_prefix)
                bridge_trace.mark("not_sent", "meshcore",
                                  reason="private, never put on a channel")
                self.health.record_message_failed(
                    "mesh_to_meshcore" if src_net == "meshtastic" else "rns_to_meshcore",
                    requeued=False,
                )
                return

            # Reply-doubling guard (2026-05-26). Meshtastic-origin content
            # (carries the "[meshtastic ch..]" wire tag) whose source identity
            # is owned by the meshtastic_reemit bridge is ALREADY delivered to
            # MeshCore cleanly by that bridge as "[Mesh:sender] text"; the
            # generic path re-injecting it as "[RNS:src] [meshtastic ch..]"
            # doubles every line on the channel. Defer to reemit ONLY when it
            # actually owns this source — for any source NOT in
            # source_identities the generic path stays the sole delivery, so
            # this can never drop a uniquely-delivered message (coverage-safe
            # by construction; verified source_identities cover the observed
            # doubled sources, 2026-05-26).
            reemit_cfg = getattr(self.config, 'meshtastic_reemit', None)
            if (reemit_cfg and getattr(reemit_cfg, 'enabled', False)
                    and "[meshtastic ch" in (content or "")):
                owned = {str(s).lower() for s in (reemit_cfg.source_identities or ())}
                candidates = {
                    (getattr(msg, 'source_id', None) or "").lower(),
                    (getattr(msg, 'source_address', None) or "").lower(),
                }
                if candidates & owned:
                    with self._stats_lock:
                        self.stats.setdefault('meshcore_bridge_reemit_dedup_drop', 0)
                        self.stats['meshcore_bridge_reemit_dedup_drop'] += 1
                    logger.debug(
                        "Bridge %s→MC: deferring to meshtastic_reemit for owned "
                        "source (reply-doubling guard): %r",
                        net_prefix, (content or "")[:48],
                    )
                    bridge_trace.mark("not_sent", "meshcore",
                                      reason="left to the re-emit bridge, not traced")
                    return

            prefix = f"[{net_prefix}:{src_label}] "
            bridged_content = prefix + content

            # MeshCore has ~160 byte text limit — truncate if needed
            if len(bridged_content.encode('utf-8')) > 160:
                from .canonical_message import _truncate_utf8
                bridged_content = _truncate_utf8(bridged_content, 160)

            # Channel resolution — channel-0 Public leak follow-up
            # (2026-05-20). Previously this call site omitted ``channel=``
            # which defaulted to 0 (Public), leaking every cross-protocol
            # broadcast onto the public slot. Resolve order:
            #   1. Per-message metadata (carries origin's channel intent)
            #   2. config.meshcore.bridge_target_channel (operator-set)
            #   3. Drop with counter — never silently broadcast on slot 0
            # Lab plumbing stays off human channels (2026-08-29): the hourly
            # gateway_rt_canary ACK was fanning onto the MC bridge channel
            # ("ack bcast-17..?", operator field report). The canary's own
            # verdict is a Meshtastic queue row + cron_verdict — dropping the
            # MC fan-out cannot affect it. Witness stat, never silent.
            if _LAB_WIRE_RE.match(content or ""):
                with self._stats_lock:
                    self.stats.setdefault('meshcore_bridge_lab_traffic_drop', 0)
                    self.stats['meshcore_bridge_lab_traffic_drop'] += 1
                logger.debug(
                    "Bridge %s→MC: lab PING/ACK kept off the channel: %r",
                    net_prefix, (content or "")[:48])
                bridge_trace.mark("not_sent", "meshcore", reason="lab test traffic")
                return

            target_channel = self._resolve_bridge_target_channel(msg)
            if target_channel < 0:
                self._note_bridge_slot_drop(msg)
                logger.warning(
                    f"Bridge {net_prefix}→MC: no valid channel "
                    f"(config.meshcore.bridge_target_channel unset or not "
                    f"0..255); dropping rather than leaking to slot 0 "
                    f"(Public). Set config.meshcore.bridge_target_channel "
                    f"to a slot to enable."
                )
                self.health.record_message_failed(
                    f"mesh_to_meshcore" if src_net == "meshtastic" else "rns_to_meshcore",
                    requeued=False,
                )
                return

            # The leg (a TRANSPORT) via the one _leg_source derivation every
            # send path uses (MeshForge c2024ca7 R3). The stats / health keys
            # below stay on src_net — they count ROUTING networks.
            if self.send_to_meshcore(bridged_content, channel=target_channel,
                                     source=self._leg_source(msg)):
                direction = f"{src_net[:4]}_to_meshcore"
                logger.info(f"Bridge {net_prefix}→MC ch{target_channel}: {bridged_content[:50]}...")
                with self._stats_lock:
                    key = f'messages_{src_net}_to_meshcore'
                    self.stats.setdefault(key, 0)
                    self.stats[key] += 1
                # No health "sent" here: send_to_meshcore returns True on
                # ENQUEUE (bridge matrix F5). The TX worker records the
                # outcome as to_meshcore sent / failed.
            else:
                logger.warning(f"Failed to bridge {net_prefix}→MC")
                with self._stats_lock:
                    self.stats['errors'] += 1
                # The slot resolved above, never metadata['channel'] (the
                # SOURCE index: a Meshtastic primary-channel broadcast
                # carries 0 = MeshCore Public). Issue #37 class, 2026-10-24.
                requeued = self._requeue_failed_message(
                    msg, "meshcore", channel_override=target_channel)
                self.health.record_message_failed(
                    f"mesh_to_meshcore" if src_net == "meshtastic" else "rns_to_meshcore",
                    requeued=requeued,
                )

        except Exception as e:
            logger.error(f"Error bridging →MeshCore: {e}")
            with self._stats_lock:
                self.stats['errors'] += 1

    def _dm_requester(self, msg, parsed: DirectedReply) -> dict:
        """Who asked (1d Q2/Q4): the leg the request came in on, its LXMF
        source (RNS only — the address a notice may go back to), and
        whether a bridge gateway RELAYED it from another mesh (the LXMF
        source is then the gateway, not the human — Q4 holds the notice).
        The decision is ONE pure function, ``requester_relay`` (r2 I1 and
        r3 I1 were both this classification — the seam + its table test)."""
        leg = self._leg_source(msg)
        lxmf = None
        if leg == "rns":
            raw = (getattr(msg, 'source_id', None)
                   or getattr(msg, 'source_address', None) or "")
            lxmf = str(raw).lower() or None
        meta = getattr(msg, 'metadata', None) or {}
        via = requester_relay(
            origin_label=parsed.origin_label,
            content=getattr(msg, 'content', None),
            title=meta.get('lxmf_title'),
            source_network=meta.get('lxmf_source_network'),
            lxmf=lxmf, bridge_ids=self._bridge_identities(),
            # missing (not via _on_lxmf_receive) = unreadable → relayed
            field_keys=meta.get('lxmf_field_keys'))
        return {"leg": leg, "lxmf": lxmf, "relayed": via is not None,
                "via": via}

    def _bridge_identities(self) -> set:
        """LXMF identities that ARE bridges: the meshtastic_reemit sources.
        NOT the default LXMF destinations — those are recipients, and the
        box's own NomadNet inbox is expected among them (gateway preflight
        `identity_matches_default_lxmf_destination`; Fable r3 I1). Never
        raises."""
        out = set()
        try:
            reemit = getattr(self.config, 'meshtastic_reemit', None)
            for s in (getattr(reemit, 'source_identities', None) or ()):
                out.add(str(s).lower())
        except Exception:  # noqa: BLE001
            pass
        return out

    def _refuse_unverified_dm(self, parsed: DirectedReply,
                              src_label: str, msg=None) -> None:
        """1d Q7: no DM; one closed row + a counter + WARNING (ids only — the
        request text is never logged). He is told only once his key proves
        the message was his (``_tell_when_proven``)."""
        with self._stats_lock:
            self.stats.setdefault('meshcore_dm_refused_unverified', 0)
            self.stats['meshcore_dm_refused_unverified'] += 1
        logger.warning(
            f"Bridge RNS→MC DM @{parsed.contact_query[:12]} REFUSED: "
            f"unverified sender {src_label} (never announced, or a bad "
            f"signature) — not sent")
        row = None
        refuse = getattr(self._meshcore_handler, 'record_dm_refusal', None)
        if refuse is not None:
            try:
                # the ?-marked source, never the sender's own tag: an
                # unverified "[Mesh:bob]" is a claim too (r4 N4)
                row = refuse({"contact": parsed.contact_query,
                              "origin": src_label},
                             "not_sent", "unverified sender")
            except Exception as e:  # noqa: BLE001 — the refusal stands
                logger.warning(f"unverified-sender row not recorded: "
                               f"{type(e).__name__}")
        try:
            to = parsed.contact_query
            self._tell_when_proven(
                msg, to, src_label,
                KEY_HERE_NOW_TEXT.format(to=f" to {notice_name(to)}"), row)
        except Exception as e:  # noqa: BLE001 — the refusal stands
            logger.warning(f"unverified sender not told: {type(e).__name__}")

    def _consumed_by_dm_leg(self, msg) -> bool:
        """1d Q1: True when ``msg`` routes as a MeshCore DM (or its Q7
        refusal). Applied at the RNS→Mesh dequeue ONLY (spec scope; the
        Mesh→RNS leg is operator decision D1, see the 1d plan). The same facts _process_bridge_to_meshcore decides on: a MeshCore
        handler, the leg enabled, not internet/MQTT origin, no MeshCore-origin
        marker, and an "@contact text" shape."""
        if not getattr(self, '_meshcore_handler', None):
            return False
        if not getattr(getattr(self.config, 'meshcore', None),
                       'dm_replies_enabled', True):
            return False
        # a handler that cannot carry a reply DM (the supervisor handler's
        # send_text takes no reply_ctx) leaves the request to the chatter
        # legs, as before 1d — never consumed into nothing (Fable r2 I3)
        if not callable(getattr(self._meshcore_handler, 'record_dm_refusal',
                                None)):
            return False
        if getattr(msg, 'via_internet', False) or \
                getattr(msg, 'origin', None) == MessageOrigin.MQTT:
            return False
        content = getattr(msg, 'content', None)
        if not isinstance(content, str):      # r2 N8: never raise here
            return False
        if any(m in content for m in _MESHCORE_ORIGIN_MARKERS):
            return False
        return parse_directed_reply(content) is not None

    def _bridge_dm_reply(self, parsed: DirectedReply, net_prefix: str,
                         src_label: str, src_net: str,
                         leg_source: Optional[str] = None,
                         requester: Optional[dict] = None) -> None:
        """Deliver a parsed "@<contact> <text>" reply as a MeshCore DM.

        The DM text carries the origin identity (the Meshtastic sender lifted
        from the wire tag when present, else the bridge-level source label) so
        the MeshCore recipient knows who is talking. reply_ctx rides to the
        handler, which registers the send's expected_ack and feeds the path
        ACK back as a [MC:reply] notice; a contact-not-found drop comes back
        the same way, so an addressed reply is never a silent void.
        """
        # Multi-gateway dedup: every MF gateway that heard the reply on RF
        # relays it here over RNS; only the first copy becomes a DM (a human
        # recipient must never get the same reply twice). Lazy attr — mixins
        # have no __init__.
        dedup = getattr(self, '_dm_reply_dedup', None)
        if dedup is None:
            dedup = RecentTextDedup()
            self._dm_reply_dedup = dedup
        if dedup.seen(parsed.contact_query, parsed.reply_text):
            with self._stats_lock:
                self.stats.setdefault('meshcore_dm_reply_dedup_drop', 0)
                self.stats['meshcore_dm_reply_dedup_drop'] += 1
            logger.debug(
                f"Bridge {net_prefix}→MC DM @{parsed.contact_query}: duplicate "
                f"relay copy dropped (multi-gateway fan-in)")
            bridge_trace.mark("not_sent", "meshcore", bridge_trace.CONTACT,
                              "same request within 60 s")
            # a DIRECT requester's repeat is not a fan-in copy: since 1d Q1
            # it has no chatter leg either, so it leaves a row (r3 N3).
            # Relayed copies stay row-less — the first copy has the row.
            # RNS leg only: a local-Meshtastic copy of a relayed request
            # still has its chatter leg and must not double-row it (r4 N2)
            if (isinstance(requester, dict) and requester.get("leg") == "rns"
                    and requester.get("relayed") is False):
                refuse = getattr(self._meshcore_handler, 'record_dm_refusal',
                                 None)
                if refuse is not None:
                    try:
                        refuse({"contact": parsed.contact_query,
                                "origin": parsed.origin_label or src_label},
                               "not_sent", "duplicate within 60 s")
                    except Exception as e:  # noqa: BLE001
                        logger.warning(f"duplicate row not recorded: "
                                       f"{type(e).__name__}")
            return

        origin = parsed.origin_label or src_label
        dm_text = f"[{net_prefix}:{origin}] {parsed.reply_text}"
        if len(dm_text.encode('utf-8')) > 160:
            from .canonical_message import _truncate_utf8
            dm_text = _truncate_utf8(dm_text, 160)
        ok = self.send_to_meshcore(
            dm_text, destination=parsed.contact_query,
            reply_ctx={"contact": parsed.contact_query, "origin": origin,
                       "requester": requester},
            source=leg_source)
        if ok:
            logger.info(
                f"Bridge {net_prefix}→MC DM @{parsed.contact_query}: "
                f"{dm_text[:50]}...")
            with self._stats_lock:
                self.stats.setdefault('meshcore_dm_reply_tx', 0)
                self.stats['meshcore_dm_reply_tx'] += 1
            # Enqueued, not delivered (F5): the TX worker counts the outcome.
        else:
            logger.warning(
                f"Bridge {net_prefix}→MC DM @{parsed.contact_query} failed to queue")
            with self._stats_lock:
                self.stats['errors'] += 1
            self.health.record_message_failed(
                "mesh_to_meshcore" if src_net == "meshtastic"
                else "rns_to_meshcore",
                requeued=False)

    def _resolve_bridge_target_channel(self, msg) -> int:
        """Resolve the MeshCore slot for a cross-protocol bridge message.

        Config-only. ``msg.metadata['channel']`` is IGNORED for cross-
        protocol bridge cargo because it carries the SOURCE protocol's
        channel index (Meshtastic channel index, or RNS context), which
        has no meaningful mapping to a MeshCore slot. Honoring it
        preserved the leak: every Meshtastic broadcast on Meshtastic
        channel 0 ended up on MeshCore slot 0 (Public) — exactly the
        privacy bug Issue #37 was meant to close. Matches the symmetric
        MC→Meshtastic direction in `_process_meshcore_to_bridge`, which
        also uses `config.meshtastic.channel` and never preserves the
        MeshCore source slot.

        Returns:
          - ``config.meshcore.bridge_target_channel`` if it is a slot
          - -1 (caller drops the message) otherwise

        PURE (review of 6a21cde3, #2): the replay path asks this BEFORE its
        private-message check, so the caller that actually drops records,
        once, via ``_note_bridge_slot_drop``.
        """
        return self._bridge_slot_config()[0]

    def _bridge_slot_config(self) -> "tuple[int, str]":
        """``(slot, state)`` for config.meshcore.bridge_target_channel.

        state ``ok`` → slot is airable; ``unset`` (None / negative, the
        default -1) → the bridge to MeshCore is off by config; ``invalid``
        → configured but not a slot. Validity is the queue's own predicate
        (``queue_row_slot``: an int 0..255, never a bool or a float — review
        of 6a21cde3, #9), so the live and replay paths cannot disagree. A
        digit string is coerced first: JSON config is not typed by the
        dataclass, and ``"1"`` worked before.
        """
        from .meshcore_outbound_mixin import queue_row_slot
        meshcore_cfg = getattr(self.config, 'meshcore', None)
        raw = getattr(meshcore_cfg, 'bridge_target_channel', -1)
        if isinstance(raw, str):
            try:
                raw = int(raw.strip())
            except ValueError:
                return -1, "invalid"
        if raw is None or (isinstance(raw, int) and not isinstance(raw, bool)
                           and raw < 0):
            return -1, "unset"
        slot = queue_row_slot({'channel': raw})
        return (slot, "ok") if slot >= 0 else (-1, "invalid")

    def _note_bridge_slot_drop(self, msg) -> None:
        """The witness for a message dropped because no slot resolved.

        Unset: ``meshcore_bridge_default_channel_drop`` only — the bridge is
        off, not failing. Invalid: ``meshcore_bridge_slot_out_of_range`` +
        DROPPED ``unsendable`` on the leg — a misconfiguration losing every
        bridged message is a delivery failure (operator 2026-10-24). One
        stat per message, never both (review of 6a21cde3, #3).
        """
        from .meshcore_outbound_mixin import MESHCORE_MAX_SLOT, _record_tx
        state = self._bridge_slot_config()[1]
        key = ('meshcore_bridge_slot_out_of_range' if state == "invalid"
               else 'meshcore_bridge_default_channel_drop')
        with self._stats_lock:
            self.stats.setdefault(key, 0)
            self.stats[key] += 1
        if state != "invalid":
            bridge_trace.mark("not_sent", "meshcore",
                              reason="no MeshCore channel is set for bridging")
        else:
            cfg = getattr(getattr(self.config, 'meshcore', None),
                          'bridge_target_channel', None)
            _record_tx("dropped", getattr(msg, 'id', None), "unsendable",
                       f"bridge_target_channel={cfg!r} not a slot "
                       f"(0..{MESHCORE_MAX_SLOT})",
                       source=self._leg_source(msg))
