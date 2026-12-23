"""``@!hex text`` from RNS is a message for ONE Meshtastic node — refuse it.

MeshForge sends such a message as a Meshtastic DM. MeshAnchor has no addressed
Meshtastic send, and until 2026-12-23 it bridged the text as chatter: every
reader of the Meshtastic channel and of the MeshCore channel saw it, with the
radio up or down. A MeshForge peer relays the original text to its peers too,
so a private message could be published by a gateway its author never wrote to.

Refused at the RNS dequeue, before BOTH radio legs and before the retry queue:
one ``not_sent`` row, a counter, a WARNING (who and to whom, never the text), and a
notice to a verified direct sender. Nothing is guessed private-to-public:

* already public on Meshtastic (a bot reply such as ``@!b29fa244 ACK!`` that
  a gateway relays): bridges as before. Known ONLY by the relay's own
  ``meshforge_source_network`` field, as in MeshForge — never by the title,
  which a private reply can inherit;
* anything else that starts with ``@!`` + a letter or digit, a mistyped node
  id included: refused. A refusal costs a resend; a publication is forever.

``@name text`` is private too, but MeshAnchor CAN deliver it: as a MeshCore DM
to that contact. It is refused only where that leg cannot take it (replies
switched off, no MeshCore radio, a handler without them) and the text would
fall through to the channels (operator 2026-12-23). Chat users read ``@name``
as a public mention, so that notice also says how to post publicly.

Host attrs: ``_consumed_by_dm_leg`` / ``_dm_requester`` / ``_route_dm_notice`` (MeshCoreBridgeMixin),
``stats``, ``_stats_lock``, ``_meshcore_handler``.
"""
import logging
import re
from types import SimpleNamespace
from typing import Any, Optional

from .base_handler import strip_unverified_mark
from .meshcore_dm_reply import DirectedReply, notice_name

logger = logging.getLogger(__name__)

#: The row's reason — a ``reason_word`` (the store refuses free text).
REASON = "private to a Meshtastic node - unsupported"
NAME_REASON = "private reply - no private way to deliver it"
_NAME_RE = re.compile(r"\s*@(\S+)\s+\S")
NAME_SHOWN_MAX = 32
_NODE_ADDR_RE = re.compile(r"\s*@(![0-9A-Za-z]{1,31})")


def private_node_address(content: Any, *,
                         source_network: Any) -> Optional[str]:
    """The ``!node`` an RNS message is addressed to, or None when it is not
    addressed to one or was already public on Meshtastic. PURE."""
    if isinstance(content, (bytes, bytearray)):
        content = bytes(content).decode("utf-8", errors="replace")
    if not isinstance(content, str):
        return None
    m = _NODE_ADDR_RE.match(strip_unverified_mark(content))
    if m is None:
        return None
    if source_network == "meshtastic":
        return None
    return m.group(1).lower()


def private_name(content: Any, *, source_network: Any) -> Optional[str]:
    """The name an untagged ``@name text`` RNS message is for, or None when
    it is not that shape or was already public on Meshtastic. PURE."""
    if not isinstance(content, str) or source_network == "meshtastic":
        return None
    m = _NAME_RE.match(strip_unverified_mark(content))
    # a tagged line ("[…] @x") does not match: bridged already, so public
    return m.group(1)[:NAME_SHOWN_MAX] if m is not None else None


class NodeAddressRefusalMixin:
    """Mixin: refuse what only an addressed Meshtastic send could carry."""

    def _refuse_node_address(self, msg: Any) -> bool:
        """True = refused; the caller must hand ``msg`` to no leg at all."""
        meta = getattr(msg, "metadata", None) or {}
        content = getattr(msg, "content", None)
        network = meta.get("lxmf_source_network")
        to = private_node_address(content, source_network=network)
        if to is not None:
            stat, reason = "rns_to_mesh_node_address_refused", REASON
            text = (f"✗ Not sent: this MeshAnchor gateway cannot send a "
                    f"private message to one Meshtastic node "
                    f"({notice_name(to)}), and it was not put on any channel. "
                    f"Send it through a MeshForge gateway.")
        else:
            to = private_name(content, source_network=network)
            if to is None or self._consumed_by_dm_leg(msg):
                return False
            stat, reason = "rns_to_mesh_name_refused", NAME_REASON
            text = (f"✗ Not sent: a message that starts with @name is "
                    f"private, and this gateway could not send it privately to "
                    f"{notice_name(to)}. It was not put on any channel. To "
                    f"post it for everyone, put a word before the @.")
        with self._stats_lock:
            self.stats[stat] = self.stats.get(stat, 0) + 1
        verified = meta.get("source_verified") is True
        who = ("" if verified else "?") + str(
            getattr(msg, "source_id", None) or "unknown")[:8]
        logger.warning(f"RNS message from {who} to {to!r} REFUSED: no private "
                       f"way to send it, and it will not go to a channel")
        try:
            self._tell_refused(msg, to, who, verified, reason, text)
        except Exception as e:  # noqa: BLE001 — the refusal stands
            logger.warning(f"private-message refusal not reported: "
                           f"{type(e).__name__}")
        return True

    def _tell_refused(self, msg: Any, to: str, who: str, verified: bool,
                      reason: str, text: str) -> None:
        row = None
        refuse = getattr(getattr(self, "_meshcore_handler", None),
                         "record_dm_refusal", None)
        if refuse is not None:
            try:
                row = refuse({"contact": to, "origin": who},
                             "not_sent", reason)
            except Exception as e:  # noqa: BLE001 — still tell the sender
                logger.warning(f"private-message refusal row not recorded: "
                               f"{type(e).__name__}")
        if not verified:
            return      # the hash is a claim: its owner did not write this
        self._route_dm_notice(SimpleNamespace(content=text, metadata={
            "dm_reply_notice": {
                "contact": to, "origin": who,
                "requester": self._dm_requester(
                    msg, DirectedReply(to, "", ""))},
            "dm_notice_row": row}))
