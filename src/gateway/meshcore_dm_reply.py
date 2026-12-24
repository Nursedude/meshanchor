"""Directed-DM reply leg — pure helpers (prototype 2026-08-28).

The use case (operator, 2026-08-28): MeshCore public-channel messages already
reach the Meshtastic side via the MC→RNS→Mesh composition, but a Meshtastic
user has no way to answer — the RNS→MC return leg lands on the private bridge
slot, which public-channel folks never see, and blanket-bridging a Meshtastic
channel onto MeshCore Public would spam a community space. This leg gives the
Meshtastic side a *deliberate, addressed* way to speak: a reply shaped

    @<contact> <text>

is delivered as a MeshCore **DM** to the matching contact (name or
pubkey-prefix, the same matching ``_find_contact`` already does) instead of a
channel broadcast — and because MeshCore DMs carry a protocol-level path ACK,
the ack is fed back to the originating mesh as a ``[MC:reply]`` notice, closing
the syn/ack loop end to end. Public channel broadcasts have no protocol ACK
at all, so a DM is the only shape on which "did they get it?" is answerable.

This module holds the protocol-free pieces: the reply parser and the
pending-ack registry. The bridge/handler wiring lives in
``meshcore_bridge_mixin.py`` (route decision) and ``meshcore_handler.py``
(send + ack correlation). Kill-switch: ``config.meshcore.dm_replies_enabled``.
"""

import math
import re
import time
import unicodedata
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from .net_prefix import split_net

# Bounded tag peeling: content arriving over the bridge carries 1-3 leading
# wire tags (e.g. "[RNS:627f] [meshtastic ch2:!abc] @p4 hi"); 4 is headroom,
# and the bound keeps a pathological input from looping.
_MAX_LEADING_TAGS = 4

_TAG_RE = re.compile(r'^\[([^\[\]]{1,60})\]\s+')

# A Meshtastic-side wire tag names the actual human sender — worth carrying
# into the DM so the MeshCore recipient knows who is talking. Both the
# "[meshtastic ch2:!abc123]" wire form and the "[Mesh:sender]" bridge form.
_MESH_SENDER_RE = re.compile(r'^(?:meshtastic\s+ch\d+|Mesh):(.+)$', re.IGNORECASE)

# "@<contact> <text>": contact is one whitespace-free token (MeshCore
# adv_names with spaces can be addressed by pubkey prefix instead); the text
# must be non-empty — a bare "@name" is not a reply.
# "@mc:" before the name is not part of it (net_prefix.py).
_AT_RE = re.compile(r'^@((?:[mM][cC]:)?\S{1,32})\s+(\S[\s\S]*)$')


class DirectedReply(NamedTuple):
    contact_query: str   # what to match against contacts (name or pubkey prefix)
    reply_text: str      # the reply body, tags and @-address stripped
    origin_label: str    # best available sender identity ('' when unknown)


def peel_tags(content: str) -> Tuple[str, str]:
    """(text after the leading wire tags, the mesh sender they name or '')."""
    body, origin = content, ""
    for _ in range(_MAX_LEADING_TAGS):
        m = _TAG_RE.match(body)
        if not m:
            break
        sender = _MESH_SENDER_RE.match(m.group(1))
        if sender:
            origin = sender.group(1).strip()
        body = body[m.end():]
    return body, origin


def parse_directed_reply(content: str) -> Optional[DirectedReply]:
    """Parse a bridged message into a directed MeshCore reply, if it is one.

    Returns None for anything that is not "@<contact> <text>" after peeling
    the leading wire tags — the caller then routes it down the existing
    channel-broadcast path unchanged. Never raises on odd input; a parse
    failure is an ordinary None (this sits on the bridge hot path).
    """
    if not content:
        return None
    body, origin = peel_tags(content)
    at = _AT_RE.match(body.lstrip())   # a typed leading space is not public
    if not at:
        return None
    net, name = split_net(at.group(1))
    if net in ("mt", "rns") or not name:
        # for another network, or for nobody. From RNS it is refused before
        # this; from Meshtastic everyone has read it already: chatter.
        return None
    if net is None and name.startswith('!'):
        # "@!hex" is Meshtastic node-id addressing, never a MeshCore contact
        # (no adv_name or pubkey hex starts with '!'). Claiming it produced a
        # guaranteed-✗ notice per bot ack ('@!b29fa244 …', Borg, 2026-08-29);
        # not ours. From RNS it is refused before this (node_address_refusal);
        # a bot reply already public on Meshtastic stays channel chatter.
        return None
    return DirectedReply(
        contact_query=name,
        reply_text=at.group(2).strip(),
        origin_label=origin,
    )


# The companion firmware's own expected-ACK table: 8 slots, written
# circularly in SEND order (MeshCore companion_radio MyMesh.h
# EXPECTED_ACK_TABLE_SIZE / MyMesh.cpp RESP_CODE_SENT, read at tag
# companion-v1.19.0, 2026-12-11). A 9th in-flight DM overwrites the oldest
# send's slot, after which the radio can never report that one's ACK.
RADIO_ACK_TABLE_SLOTS = 8


MIN_DM_ACK_WINDOW_S = 2.0
"""Floor on one watch's window. One constant for the registry and the
reply store's row (MA 1b review r2 N3, hfm #5)."""


class DmAckOutcome(NamedTuple):
    """One watched DM's ending. ``kind`` is one of:

    - ``delivered``    — the recipient's radio decoded it (the ACK is
      end-to-end: only sender + recipient hold the key that makes the code)
    - ``late``         — the same proof, arriving after the window closed
    - ``no_ack_seen``  — the window closed with no ACK: UNKNOWN, never failed
    - ``overwritten``  — the radio's ack table dropped this send's slot:
      unobservable from here on
    """
    kind: str
    code: str
    ctx: Dict[str, Any]
    window_s: float
    elapsed_s: float
    # overwritten only: "table" (8 later sends) or "same_code" (r4)
    reason: str = ""


class PendingDmAcks:
    """Bounded registry of DM sends awaiting their end-to-end MeshCore ACK.

    Every registered watch ends in one final reported outcome (BIC-2 MA
    slice 1a, operator 12-11): ``match`` → delivered, ``expire`` →
    no_ack_seen, ``register``/``note_send`` → overwritten — plus at most
    one late correction: a no_ack_seen watch is kept in a bounded late ring,
    and an ACK after the window reports ``late`` (Fable r2: the pair is by
    design — "no receipt … it may still have arrived" then "✓ … late").
    So outcome COUNTERS count events, not watches: expired + late can both
    include one watch. Nothing ages out silently. The late count is what
    sizes the window. One more shape (Fable r3): an ACK past the deadline
    but before the next sweep reports ``late`` as that watch's only outcome
    — a true statement, the sweep simply had not run yet.
    Only touched from the handler's single asyncio loop, so no lock.

    Overwrite is judged the way the radio does it: by SEND COUNT. Every DM
    the companion sends takes the next of its ``RADIO_ACK_TABLE_SLOTS``
    slots, watched or not, so every successful DM send must reach
    ``register`` (watched) or ``note_send`` (unwatched). A watch with that
    many later sends is unconfirmable. ⚠️ Sends by ANOTHER client of the
    same companion are invisible here, so this is a lower bound on
    overwrites — a watch may still read "no ack seen" when its slot is gone.
    So is a failed send whose radio still transmitted (a lost response
    frame / timeout): it reaches neither register nor note_send.
    """

    def __init__(self, max_pending: int = RADIO_ACK_TABLE_SLOTS,
                 late_keep: int = 32):
        self._max = max_pending
        self._late_keep = late_keep
        self._sends = 0                 # DM sends seen, watched or not
        self._pending: Dict[str, Dict[str, Any]] = {}
        self._late: Dict[str, Dict[str, Any]] = {}

    def _advance(self) -> List[DmAckOutcome]:
        """Count one DM send; report watches whose radio slot it reused."""
        self._sends += 1
        now = time.monotonic()
        out: List[DmAckOutcome] = []
        for code in [c for c, e in self._pending.items()
                     if self._sends - e["seq"] >= self._max]:
            e = self._pending.pop(code)
            out.append(DmAckOutcome("overwritten", code, e["ctx"],
                                    e["window"], now - e["sent"], "table"))
        return out

    def note_send(self) -> List[DmAckOutcome]:
        """An UNWATCHED DM went out: it still takes a radio ack slot."""
        return self._advance()

    def register(self, code_hex: str, ctx: Dict[str, Any],
                 timeout_s: float) -> List[DmAckOutcome]:
        """Watch a send; return the watches its arrival overwrote.

        Inputs are validated BEFORE any state changes (Fable r2): a bad ctx
        or timeout raises with the registry untouched, so no watch it would
        have overwritten disappears unreported."""
        entry_ctx = dict(ctx)                       # raises on a non-mapping
        if not math.isfinite(timeout_s):
            raise ValueError(f"non-finite DM ack timeout {timeout_s!r}")
        now = time.monotonic()
        code = (code_hex or "").lower()
        out: List[DmAckOutcome] = []
        old = self._pending.pop(code, None)
        if old is not None:
            # same code twice: the radio cannot tell the sends apart
            out.append(DmAckOutcome("overwritten", code, old["ctx"],
                                    old["window"], now - old["sent"],
                                    "same_code"))
        # an earlier closed watch with this code already had its outcome;
        # keeping it would let this send's ACK read as ITS late receipt
        self._late.pop(code, None)
        out.extend(self._advance())
        window = max(MIN_DM_ACK_WINDOW_S, timeout_s)
        self._pending[code] = {"ctx": entry_ctx, "sent": now,
                               "seq": self._sends, "window": window,
                               "deadline": now + window}
        return out

    def match(self, code_hex: str) -> Optional[DmAckOutcome]:
        """Claim an ACK code: delivered inside the window, late after it."""
        code = (code_hex or "").lower()
        if not code:
            return None
        now = time.monotonic()
        e = self._pending.pop(code, None)
        if e is not None:
            kind = "delivered" if now <= e["deadline"] else "late"
        else:
            e = self._late.pop(code, None)
            if e is None:
                return None
            kind = "late"
        return DmAckOutcome(kind, code, e["ctx"], e["window"], now - e["sent"])

    def expire(self) -> List[DmAckOutcome]:
        """Close every watch past its deadline — each reported once."""
        now = time.monotonic()
        out: List[DmAckOutcome] = []
        for code in [c for c, e in self._pending.items()
                     if e["deadline"] < now]:
            e = self._pending.pop(code)
            out.append(DmAckOutcome("no_ack_seen", code, e["ctx"],
                                    e["window"], now - e["sent"]))
            self._late[code] = e
            while len(self._late) > self._late_keep:
                del self._late[next(iter(self._late))]
        return out

    def abandon(self) -> int:
        """The watcher is stopping: drop every watch (and the late ring) and
        return how many were still pending — the caller witnesses them.
        Cleared so a re-entered loop never counts or sweeps them again."""
        n = len(self._pending)
        self._pending.clear()
        self._late.clear()
        return n

    def __len__(self) -> int:
        return len(self._pending)


class RecentTextDedup:
    """Short-window dedup for directed DMs.

    The same "@<contact> <text>" reply legitimately arrives at this bridge
    more than once — every MeshForge gateway that heard it on RF fans it out
    to the same LXMF destinations — and a human must not receive the same DM
    twice. Keyed on (contact, text) with a monotonic window; bounded; pruned
    on every call. Single-thread use (the bridge loop)."""

    def __init__(self, window_s: float = 60.0, max_entries: int = 64):
        self._window = window_s
        self._max = max_entries
        self._seen: Dict[tuple, float] = {}

    def seen(self, contact: str, text: str) -> bool:
        """True if this (contact, text) was already sent inside the window.
        Records the sighting either way."""
        now = time.monotonic()
        for k in [k for k, t in self._seen.items() if now - t > self._window]:
            del self._seen[k]
        key = (contact, text)
        hit = key in self._seen
        if not hit and len(self._seen) >= self._max:
            oldest = min(self._seen, key=self._seen.get)
            del self._seen[oldest]
        self._seen[key] = now
        return hit


NAME_WITHHELD = "(name withheld)"


def notice_name(name: Any) -> str:
    """A contact/origin name as it may appear in a mesh notice.

    A name containing "ack" (Jack, Mack, KH6ACK) is WITHHELD (operator
    12-11): a third-party mesh auto-responder answers on "ack" and its exact
    trigger rule is unknown, so only full withholding is safe — the
    2026-08-29 notice→bot→notice bounce (see ``_emit_dm_notice``).

    Checked after NFKD with combining marks dropped (Fable r4: "Jáck",
    "açk"), then NFKC casefold with every non-alphanumeric character
    dropped (r3: fullwidth "ａｃｋ", "a<ZWSP>ck", "a<NUL>ck"), so a bot that
    normalises cannot be fed one either. Over-withholding a name that spans
    "a ck" is the accepted cost."""
    s = str(name)
    bare = "".join(ch for ch in unicodedata.normalize("NFKD", s)
                   if not unicodedata.combining(ch))
    folded = "".join(ch for ch in unicodedata.normalize("NFKC", bare).casefold()
                     if ch.isalnum())
    # and the ASCII-only reading (Fable r5: "aéck", "Aȼck" read "ack" to a
    # bot that drops non-ASCII)
    ascii_only = "".join(ch for ch in s.casefold() if ch.isascii() and ch.isalnum())
    return NAME_WITHHELD if ("ack" in folded or "ack" in ascii_only) else s


def notice_reason(err: Any) -> str:
    """A companion error string as it may appear in a mesh notice: one that
    would carry "ack" (e.g. a ...PACKET... code) becomes generic, so the
    requester still hears the refusal instead of the backstop eating it."""
    s = str(err)
    return "companion error" if notice_name(s) == NAME_WITHHELD else s


def ack_code_hex(value: Any) -> str:
    """Normalize an expected_ack / ACK-event code to lowercase hex.

    meshcore_py hands ``expected_ack`` as bytes on the send result and
    ``code`` as a hex string on the ACK event; both funnel through here so
    the registry keys always compare equal. Unrecognized shapes normalize
    to '' (never registered, never matched — the notice simply isn't sent,
    which is the honest outcome for an uncorrelatable ACK).
    """
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    if isinstance(value, str):
        return value.strip().lower()
    return ""


_REASON_TOKEN = re.compile(r"[A-Za-z0-9_]{1,40}")     # fullmatch only


def companion_reason_word(evt: Any) -> str:
    """The companion's reason as a bare TOKEN (``code_string`` first, then
    ``reason``), else the fixed word "companion error". meshcore_py's
    ``{"error": str(e)}`` is free text that can quote the message being sent:
    never stored (MA 1b review r2 N1 + r5 I1, same kind twice → this seam).
    Never raises."""
    try:
        payload = getattr(evt, "payload", None)
        if isinstance(payload, dict):
            for key in ("code_string", "reason"):
                v = payload.get(key)
                if isinstance(v, str) and _REASON_TOKEN.fullmatch(v):
                    return v
    except Exception:
        pass
    return "companion error"


def companion_device_refusal(evt: Any) -> bool:
    """True only on POSITIVE evidence the companion refused: a device ERR
    frame (reader.py: ``{"error_code": n, "code_string": "ERR_CODE_…"}``).
    Every other ERROR event — meshcore_py's "timeout" / "no_event_received"
    after its wait expired, a bare "error", an empty payload — may follow a
    send that already keyed: UNKNOWN, never "not delivered". MA 1b review
    r3 + r4 (same kind twice → this seam: the default is the honest side).
    Never raises."""
    try:
        payload = getattr(evt, "payload", None)
        if not isinstance(payload, dict):
            return False
        code = payload.get("error_code")
        cs = payload.get("code_string")
        # a VALUE, not a key: None / "" / a bool is no evidence (r5 nit 5)
        return ((isinstance(code, int) and not isinstance(code, bool))
                or (isinstance(cs, str) and cs.strip() != ""))
    except Exception:
        return False


def companion_error(evt: Any) -> Optional[str]:
    """meshcore_py (2.3.14) ``send_msg`` / ``send_chan_msg`` return an Event
    and NEVER raise: a companion timeout, ``no_event_received`` or a device
    ERR frame arrive as ``Event(EventType.ERROR, {"reason": ...})``
    (``meshcore/commands/base.py`` ``send()``). Returns the reason string
    when the send failed, None when it succeeded or when the object is not
    Event-shaped (simulator / test double returning None or bool: absence
    of an error is not an error). Reviewer finding 2026-09-23: the handler
    recorded every ERROR event as SENT."""
    is_err = getattr(evt, "is_error", None)
    try:
        if not (callable(is_err) and is_err()):
            return None
    except Exception:
        return None
    payload = getattr(evt, "payload", None)
    if isinstance(payload, dict):
        # reader.py dispatches a device ERR frame as {"error_code": n,
        # "code_string": "ERR_CODE_..."} — no "reason" key (review C).
        return str(payload.get("reason") or payload.get("error")
                   or payload.get("code_string") or "error")
    return "error"
