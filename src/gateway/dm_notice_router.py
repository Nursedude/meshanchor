"""A reply notice goes ONLY to the requester — BIC-2 MA 1d (operator grilling
12-12 Q1–Q8, `.claude/plans/bic2_ma_1d_requester_only_notices_2026_12_12.md`).

Before 1d the ``[MC:reply]`` notice fanned out "like any MeshCore-origin
traffic": MC→Mesh on the bridge channel + MC→RNS to the STATIC default LXMF
destinations — never the requester. The 1c END drill measured it on moc's
public Meshtastic channel and its MQTT JSON. Now:

* Q2 — a direct LXMF to the request's LXMF source address, and only there.
  No static destinations, no channel, no MC→Mesh, no broadcast fallback.
* Q3 — identity unknown: one ``request_path``, then retry each bridge-loop
  tick up to ``NOTICE_PATH_WAIT_S``; past it the row reads ``undeliverable``
  + a counter. No in-loop busy-wait — but the rnsd lookups
  (``has_path`` / ``request_path`` / ``recall``) run UNBOUNDED on the bridge
  loop, once per waiting notice per tick (≤ ``NOTICE_PENDING_MAX``), like
  ``send_to_rns``: a wedged rnsd stalls the loop here too (Fable r2 N6).
  ``call_boundary`` only times them.
* Q4 — a requester relayed from another mesh (a Meshtastic user via a bridge
  gateway, or our own Meshtastic radio): ``held``, not sent. Sending to them
  privately is a later MF slice.
* Q6 — the notice leg's state comes from the LXMF receipt: ``sent`` →
  ``delivered`` / ``failed``. Never assumed.

Every state lands on the reply's row through the handler
(``note_dm_notice``); a row the handler cannot write is witnessed there.

Host attrs (RNSMeshtasticBridge): ``_meshcore_handler``, ``stats``,
``_stats_lock``, ``_lxmf_router``, ``_lxmf_source``, ``_connected_rns``.
All pending-list access is on the bridge-loop thread (``_route_dm_notice``
runs from ``_process_meshcore_to_bridge``, ``_drain_dm_notices`` from the
loop); only the LXMF receipt callbacks run elsewhere, and they touch only
the store. ``_note_if_newest`` holds the notice lock across the store write
(≤ the store's 0.5 s busy timeout), so a receipt on a busy store can delay
the loop's newest-check by that much (r2 N6, accepted: human-paced traffic).
"""
from __future__ import annotations

import logging
import re
import threading
import time
from collections import OrderedDict, deque
from typing import Any, Dict, List, Optional, Tuple

from utils.boundary_timing import call_boundary
from utils.tx_guard import assert_rns_tx_allowed

from .notice_limit import reverified, route_known

logger = logging.getLogger(__name__)

#: Q3: how long an unknown requester identity may stay unresolved before the
#: notice is recorded ``undeliverable``. An announce answers a path request in
#: seconds on a live link; 60 s covers a slow multi-hop path (operator Q3).
NOTICE_PATH_WAIT_S = 60.0
#: Bound on notices waiting for a path (human-paced traffic: a backlog this
#: deep means RNS is wedged, and each one is recorded, never dropped silently).
NOTICE_PENDING_MAX = 32
#: Q4 wording — a reason_word (the store refuses free text).
HELD_REASON = "no private path to a Meshtastic requester yet"
HELD_RELAY_REASON = "no private path to a relayed requester yet"
UNKNOWN_IDENTITY = "requester identity unknown"
#: past the bound with no RNS link: the CHANNEL was down, not the requester
#: unknown (review r1 #3, hfm #1/#2)
RNS_DOWN = "rns not connected"
NO_PATH = "no path to the requester"
LOOKUP_ERROR = "rns lookup error"
NOT_HIS = "sender signature invalid"
#: a refusal notice held back by the per-person limit (node_address_refusal)
ENOUGH_TOLD = "told already or 3 times this hour"
#: rows whose newest-notice number is remembered (a row older than this
#: has no notice still in flight: the late ring is far smaller)
NOTICE_SEQ_CAP = 512
_LXMF_HEX = re.compile(r"[0-9a-f]{32}")
NOTICE_PREFIX = "[MC:reply] "
NOTICE_TITLE = "MeshAnchor Gateway"


def _rns_modules():
    """(RNS, LXMF) — a seam the tests replace."""
    import LXMF
    import RNS
    return RNS, LXMF


def _mono() -> float:
    return time.monotonic()


#: LXMF field keys a HUMAN client (Sideband, NomadNet, MeshChat, Columba)
#: sets on its own message — the ALLOWLIST (Fable r4 I1: three rounds of
#: "detect the relay" each missed a new relay shape; a denylist defaults
#: every new shape to DIRECT). Read from LXMF.py: telemetry 0x02/0x03, icon
#: 0x04, attachments 0x05, image 0x06, audio 0x07, thread 0x08, commands /
#: results 0x09/0x0A, ticket 0x0C, renderer 0x0F, reply-to / quote 0x30/0x31,
#: reaction / comment / continuation 0x40–0x42. NOT here, so a relay:
#: embedded LXMs 0x01 (a forwarded message), group 0x0B, event 0x0D, RNR refs
#: 0x0E, custom / non-specific / debug 0xFB–0xFF, and EVERY non-int key
#: (MeshForge's ``meshforge_*`` relay fields).
CLIENT_FIELD_KEYS = frozenset({0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08,
                               0x09, 0x0A, 0x0C, 0x0F, 0x30, 0x31,
                               0x40, 0x41, 0x42})
#: titles a bridge authors (MF/MA broadcast bridges, gateway sends, MF peer
#: relay) — a clean body under one of these is a relay (r4 N1)
BRIDGE_TITLES = frozenset({"meshtastic", "meshcore", "meshanchor gateway",
                           "meshforge", "meshforge gateway",
                           "meshforge gateway (relay)"})


def requester_relay(*, origin_label: Any, content: Any, title: Any,
                    source_network: Any, lxmf: Optional[str],
                    bridge_ids: Any, field_keys: Any = ()) -> Optional[str]:
    """Was this request RELAYED by a bridge from another mesh? PURE.

    Returns ``"meshtastic"`` (relayed, and Meshtastic is KNOWN to be the
    origin), ``"relay"`` (relayed, origin mesh not known), or None (a
    direct requester). FAILS CLOSED: a held notice costs one notice; a
    notice sent to a bridge fronting a public channel publishes it.

    Signals: a Meshtastic sender tag the parser lifted; ANY leading wire tag
    (``[Mesh] …``, ``[RNS:627f] …``); MeshForge's relay field
    ``meshforge_source_network`` other than rns (MF relays a CLEAN body —
    Fable r2 I1); an LXMF title ``… via <mesh>``; a source that is a bridge
    identity (``bridge_ids`` = the reemit sources — NOT the default LXMF
    destinations, which include the operator's own inbox: Fable r3 I1).
    """
    net = source_network if isinstance(source_network, str) else None
    t = title if isinstance(title, str) else ""
    if (origin_label or (net or "").lower() == "meshtastic"
            or t.endswith(" via Meshtastic")):
        return "meshtastic"
    if (isinstance(content, str) and content.lstrip().startswith("[")) \
            or (net is not None and net.lower() != "rns") \
            or " via " in t \
            or t.strip().casefold() in BRIDGE_TITLES \
            or (lxmf is not None and lxmf in (bridge_ids or ())) \
            or not _client_fields_only(field_keys):
        return "relay"
    return None


def _client_fields_only(field_keys: Any) -> bool:
    """True only when every LXMF field key is on the human-client
    allowlist. Unreadable (not a list/tuple, or None) is NOT client-only:
    the ingress writes ``()`` for "no fields"."""
    if not isinstance(field_keys, (list, tuple)):
        return False
    return all(isinstance(k, int) and not isinstance(k, bool)
               and k in CLIENT_FIELD_KEYS for k in field_keys)


def notice_route(requester: Any) -> Tuple[str, str]:
    """Where a notice may go. PURE.

    ``("lxmf", hash_hex)`` — a direct, verified RNS requester;
    ``("held", why)`` — relayed from another mesh, or our Meshtastic radio;
    ``("undeliverable", why)`` — anything else. There is no broadcast branch.
    """
    if not isinstance(requester, dict):
        return ("undeliverable", UNKNOWN_IDENTITY)
    leg = requester.get("leg")
    if leg == "meshtastic" or requester.get("via") == "meshtastic":
        return ("held", HELD_REASON)
    # fails CLOSED on a malformed requester (r4 N3): only an explicit
    # relayed=False with no via may go direct
    if requester.get("relayed") is not False \
            or requester.get("via") is not None or leg == "mqtt":
        # the origin mesh is NOT known: never claim Meshtastic (r3 N4)
        return ("held", HELD_RELAY_REASON)
    lxmf = requester.get("lxmf")
    if leg == "rns" and isinstance(lxmf, str) and _LXMF_HEX.fullmatch(lxmf):
        return ("lxmf", lxmf)
    return ("undeliverable", UNKNOWN_IDENTITY)


class DmNoticeRouterMixin:
    """Mixin: route each ``[MC:reply]`` notice to its requester only."""

    def _dm_notice_count(self, stat: str) -> None:
        with self._stats_lock:
            self.stats[stat] = self.stats.get(stat, 0) + 1

    def _note_notice(self, row: Optional[int], state: str,
                     reason: str = "") -> None:
        """The notice leg onto the reply's row. Never raises."""
        handler = getattr(self, "_meshcore_handler", None)
        note = getattr(handler, "note_dm_notice", None)
        if note is None:
            self._dm_notice_count("meshcore_dm_notice_unrecorded")
            return
        try:
            note(row, state, reason)
        except Exception as e:  # noqa: BLE001 — witnessed
            self._dm_notice_count("meshcore_dm_notice_unrecorded")
            logger.warning(f"DM notice state {state} not recorded: "
                           f"{type(e).__name__}")

    # ── one row, several notices (review r1 #5) ──
    # A row can carry a no_receipt notice and then a late one. Each notice
    # takes the row's next sequence number; a receipt (LXMF thread) or a
    # still-pending send writes the row only while its notice is the
    # newest. The lock makes "is it newest" + the write one step.

    def _notice_lock(self) -> threading.Lock:
        return self.__dict__.setdefault("_dm_notice_lock", threading.Lock())

    def _claim_notice_seq(self, row: Optional[int]) -> int:
        """The notice's number for its row; 0 = untracked. A row that is
        not an int (store down at acceptance) is never tracked: notices for
        DIFFERENT requesters must not supersede each other (Fable r2 I2)."""
        if not isinstance(row, int) or isinstance(row, bool):
            return 0
        seqs = self.__dict__.setdefault("_dm_notice_seq", OrderedDict())
        with self._notice_lock():
            seq = seqs.pop(row, 0) + 1
            seqs[row] = seq
            while len(seqs) > NOTICE_SEQ_CAP:
                seqs.popitem(last=False)
            return seq

    def _is_newest(self, row: Optional[int], seq: int) -> bool:
        """Caller holds the notice lock. An untracked notice (seq 0) is
        always newest. A tracked row EVICTED from the map reads STALE
        (r2 N5): its row then keeps the state it has ("sent" = no receipt
        yet) rather than let an old receipt overwrite a newer one."""
        if seq == 0:
            return True
        return self.__dict__.get("_dm_notice_seq", {}).get(row) == seq

    def _note_if_newest(self, row: Optional[int], seq: int, state: str,
                        reason: str = "") -> bool:
        with self._notice_lock():
            if not self._is_newest(row, seq):
                self._dm_notice_count("meshcore_dm_notice_stale_receipt")
                return False
            self._note_notice(row, state, reason)
            return True

    def _route_dm_notice(self, notice: Any) -> None:
        """Decide and act on one notice (Q2/Q3/Q4). Never raises."""
        try:
            meta = getattr(notice, "metadata", None) or {}
            ctx = meta.get("dm_reply_notice") or {}
            row = meta.get("dm_notice_row")
            kind, where = notice_route(
                ctx.get("requester") if isinstance(ctx, dict) else None)
        except Exception as e:  # noqa: BLE001 — witnessed
            self._dm_notice_count("meshcore_dm_notice_route_error")
            logger.warning(f"DM notice not routed: {type(e).__name__}")
            return
        seq = self._claim_notice_seq(row)
        if kind == "held":
            self._dm_notice_count("meshcore_dm_notice_held")
            logger.info(f"DM notice held (row {row}): {where}")
            self._note_notice(row, "held", where)
            return
        if kind == "undeliverable":
            self._undeliverable(row, where)
            return
        pending: List[Dict[str, Any]] = self.__dict__.setdefault(
            "_dm_notice_pending", [])
        if len(pending) >= NOTICE_PENDING_MAX:
            self._undeliverable(row, "notice backlog full")
            return
        pending.append({"dest": where, "row": row, "seq": seq,
                        "text": NOTICE_PREFIX + str(notice.content),
                        # set = the sender is a claim until LXMF, asked
                        # again with his key here, says these bytes are his
                        "recheck": meta.get("lxmf_recheck"),
                        "allow": meta.get("allow"),
                        # set = a refusal: at most three an hour each
                        "last_words": meta.get("last_words") or (
                            getattr(self, "_last_words", None)
                            if meta.get("dm_refusal") else None),
                        "known_route_only": bool(
                            meta.get("lxmf_recheck")
                            or meta.get("known_route_only")),
                        "deadline": _mono() + NOTICE_PATH_WAIT_S,
                        "asked": False, "why": UNKNOWN_IDENTITY})
        self._drain_dm_notices()

    def _notice_from_rx(self, notice: Any) -> None:
        """Hand a notice over from the LXMF thread: the pending list belongs
        to the bridge loop. Bounded; the oldest gives way."""
        self.__dict__.setdefault("_dm_notice_inbox",
                                 deque(maxlen=8)).append(notice)

    def _undeliverable(self, row: Optional[int], why: str) -> None:
        self._dm_notice_count("meshcore_dm_notice_undeliverable")
        logger.warning(f"DM notice undeliverable (row {row}): {why}")
        self._note_notice(row, "undeliverable", why)

    def _drain_dm_notices(self) -> None:
        """Try every waiting notice once (bridge-loop tick). Never raises."""
        inbox = self.__dict__.get("_dm_notice_inbox")
        while inbox:             # left by the LXMF thread (_notice_from_rx)
            self._route_dm_notice(inbox.popleft())
        pending = self.__dict__.get("_dm_notice_pending")
        if not pending:
            return
        keep = []
        for p in list(pending):
            with self._notice_lock():
                newest = self._is_newest(p["row"], p["seq"])
            if not newest:
                # a newer notice for this row exists: this one never goes
                self._dm_notice_count("meshcore_dm_notice_superseded")
                continue
            try:
                done = self._try_send_dm_notice(p)
            except Exception as e:  # noqa: BLE001 — witnessed, row closed
                # only the HANDOFF raises out of _try_send (r1 #4)
                self._dm_notice_count("meshcore_dm_notice_send_error")
                logger.warning(f"DM notice send failed (row {p['row']}): "
                               f"{type(e).__name__}")
                self._note_if_newest(p["row"], p["seq"], "failed",
                                     type(e).__name__)
                continue
            if done:
                continue
            if _mono() > p["deadline"]:
                # the reason is what we last SAW, never assumed (r1 #3)
                self._undeliverable(p["row"], p["why"])
                continue
            keep.append(p)
        pending[:] = keep

    def _ask_known_route(self, RNS: Any, dest_hash: bytes) -> None:
        """A claimed or unlisted sender is never searched for: ask only where
        rnsd can answer from its own table. Own thread; never raises."""
        short = dest_hash.hex()[:8]
        try:
            if call_boundary("rnsd.next_hop", route_known, RNS, dest_hash,
                             target=short):
                call_boundary("rnsd.request_path", RNS.Transport.request_path,
                              dest_hash, target=short)
        except Exception as e:  # noqa: BLE001 — the notice then times out
            self._dm_notice_count("meshcore_dm_notice_lookup_error")
            logger.warning(f"DM notice route question to rnsd failed "
                           f"({short}): {type(e).__name__}")

    def _lookup_identity(self, p: Dict[str, Any], RNS: Any) -> Any:
        """The requester's identity, or None (p["why"] says why). A lookup
        that raises (a boundary timeout on a wedged rnsd, #68) is not a
        send failure: witnessed, retried until the deadline (r1 #4)."""
        dest_hash = bytes.fromhex(p["dest"])
        short = p["dest"][:8]
        try:
            if not call_boundary("rnsd.has_path", RNS.Transport.has_path,
                                 dest_hash, target=short):
                # identity was KNOWN at request time (Q7): the gap is the
                # path, not who they are (Fable r2 N7)
                p["why"] = NO_PATH
                if not p["asked"]:
                    p["asked"] = True
                    if p.get("known_route_only"):
                        # off the loop: a hung rnsd would hold it
                        from . import bridge_rns_events_mixin as ev
                        ev._spawn(self._ask_known_route, RNS, dest_hash)
                        return None
                    call_boundary("rnsd.request_path",
                                  RNS.Transport.request_path,
                                  dest_hash, target=short)
                return None
            identity = call_boundary("rnsd.identity_recall",
                                     RNS.Identity.recall, dest_hash,
                                     target=short)
            if identity is None:
                p["why"] = UNKNOWN_IDENTITY
                if not p["asked"]:
                    # after a restart rnsd has his announce, we do not: it
                    # answers this from its own table (live 2026-12-23)
                    p["asked"] = True
                    call_boundary("rnsd.request_path",
                                  RNS.Transport.request_path,
                                  dest_hash, target=short)
        except Exception as e:  # noqa: BLE001 — witnessed, retried
            self._dm_notice_count("meshcore_dm_notice_lookup_error")
            logger.warning(f"DM notice path lookup failed (row {p['row']}): "
                           f"{type(e).__name__} — retrying")
            p["why"] = LOOKUP_ERROR
            return None
        return identity

    def _try_send_dm_notice(self, p: Dict[str, Any]) -> bool:
        """True = handed to LXMF (row ``sent``); False = not yet (no RNS,
        no path, no identity — p["why"] says which). Raises only on the
        handoff (the caller records ``failed``)."""
        if (not getattr(self, "_connected_rns", False)
                or getattr(self, "_lxmf_source", None) is None
                or getattr(self, "_lxmf_router", None) is None):
            p["why"] = RNS_DOWN
            return False
        RNS, LXMF = _rns_modules()
        short = p["dest"][:8]
        identity = self._lookup_identity(p, RNS)
        if identity is None:
            return False
        if p.get("recheck"):
            verdict = reverified(p["recheck"])
            if verdict is None:
                p["why"] = UNKNOWN_IDENTITY
                return False
            if not verdict:
                self._undeliverable(p["row"], NOT_HIS)
                return True
            if p.get("allow") and not p["allow"]():
                return True      # proven, and already told today
        text = p["text"]
        if p.get("last_words"):
            text = p["last_words"](p["dest"], text)
            if text is None:
                self._dm_notice_count("meshcore_dm_notice_limited")
                self._note_if_newest(p["row"], p["seq"], "held", ENOUGH_TOLD)
                return True
        destination = RNS.Destination(identity, RNS.Destination.OUT,
                                      RNS.Destination.SINGLE, "lxmf",
                                      "delivery")
        lxm = LXMF.LXMessage(destination, self._lxmf_source, text,
                             NOTICE_TITLE,
                             desired_method=LXMF.LXMessage.DIRECT)
        row, seq = p["row"], p["seq"]
        try:
            lxm.register_delivery_callback(
                lambda _r: self._note_if_newest(row, seq, "delivered"))
            lxm.register_failed_callback(
                lambda _r: self._note_if_newest(row, seq, "failed",
                                                "lxmf delivery failed"))
        except (AttributeError, TypeError):
            # no receipt → the leg can only ever read "sent": witnessed
            self._dm_notice_count("meshcore_dm_notice_no_receipt_hook")
        assert_rns_tx_allowed(kind="lxmf_outbound",
                              detail=f"dm notice -> {short}")
        # "sent" BEFORE the handoff: a receipt on LXMF's thread can land
        # before handle_outbound returns, and must not be overwritten by
        # it. A handoff that raises is overwritten with "failed" by the
        # caller.
        if not self._note_if_newest(row, seq, "sent"):
            return True          # superseded between the drain check and now
        call_boundary("rnsd.handle_outbound", self._lxmf_router.handle_outbound,
                      lxm, target=short)
        self._dm_notice_count("meshcore_dm_notice_sent")
        logger.info(f"DM notice sent to requester {short} (row {row})")
        return True
