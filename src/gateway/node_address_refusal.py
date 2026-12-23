"""``@!hex text`` from RNS is a message for ONE Meshtastic node — refuse it.

MeshForge sends such a message as a Meshtastic DM. MeshAnchor has no addressed
Meshtastic send, and until 2026-12-23 it bridged the text as chatter: every
reader of the Meshtastic channel and of the MeshCore channel saw it, with the
radio up or down. A MeshForge peer relays the original text to its peers too,
so a private message could be published by a gateway its author never wrote to.

Refused at the RNS dequeue, before BOTH radio legs and before the retry queue:
one ``not_sent`` row, a counter, a WARNING (ids only, never the text), and a
notice to a verified direct sender. Nothing is guessed private-to-public:

* already public on Meshtastic (a bot reply such as ``@!b29fa244 ACK!`` that
  a gateway relays): bridges as before. Known ONLY by the relay's own
  ``meshforge_source_network`` field, as in MeshForge — never by the title,
  which a private reply can inherit;
* anything else that starts with ``@!`` + a letter or digit, a mistyped node
  id included: refused. A refusal costs a resend; a publication is forever.

Host attrs: ``_dm_requester`` / ``_route_dm_notice`` (MeshCoreBridgeMixin),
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


class NodeAddressRefusalMixin:
    """Mixin: refuse what only an addressed Meshtastic send could carry."""

    def _refuse_node_address(self, msg: Any) -> bool:
        """True = refused; the caller must hand ``msg`` to no leg at all."""
        meta = getattr(msg, "metadata", None) or {}
        node = private_node_address(
            getattr(msg, "content", None),
            source_network=meta.get("lxmf_source_network"))
        if node is None:
            return False
        with self._stats_lock:
            self.stats["rns_to_mesh_node_address_refused"] = (
                self.stats.get("rns_to_mesh_node_address_refused", 0) + 1)
        verified = meta.get("source_verified") is True
        who = ("" if verified else "?") + str(
            getattr(msg, "source_id", None) or "unknown")[:8]
        logger.warning(f"RNS message from {who} to one Meshtastic node "
                       f"({node}) REFUSED: MeshAnchor cannot send it "
                       f"privately, and will not send it to a channel")
        try:
            self._tell_node_address_refused(msg, node, who, verified)
        except Exception as e:  # noqa: BLE001 — the refusal stands
            logger.warning(f"node-address refusal not reported: "
                           f"{type(e).__name__}")
        return True

    def _tell_node_address_refused(self, msg: Any, node: str, who: str,
                                   verified: bool) -> None:
        row = None
        refuse = getattr(getattr(self, "_meshcore_handler", None),
                         "record_dm_refusal", None)
        if refuse is not None:
            try:
                row = refuse({"contact": node, "origin": who},
                             "not_sent", REASON)
            except Exception as e:  # noqa: BLE001 — still tell the sender
                logger.warning(f"node-address refusal row not recorded: "
                               f"{type(e).__name__}")
        if not verified:
            return      # the hash is a claim: its owner did not write this
        text = (f"✗ Not sent: this MeshAnchor gateway cannot send a private "
                f"message to one Meshtastic node ({notice_name(node)}), and "
                f"it was not put on any channel. Send it through a MeshForge "
                f"gateway.")
        self._route_dm_notice(SimpleNamespace(content=text, metadata={
            "dm_reply_notice": {
                "contact": node, "origin": who,
                "requester": self._dm_requester(
                    msg, DirectedReply(node, "", ""))},
            "dm_notice_row": row}))
