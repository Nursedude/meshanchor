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
import copy
import logging
import re
from types import SimpleNamespace
from typing import Any, Optional

from .base_handler import strip_unverified_mark
from .dm_notice_router import notice_route
from .meshcore_dm_reply import DirectedReply, notice_name
from .notice_limit import NoticeLimit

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


KEY_AGAIN_S, KEY_ASKS_PER_HOUR = 60.0, 6
UNLISTED_AGAIN_S, UNLISTED_PER_HOUR = 86400.0, 6
UNLISTED_TEXT = (
    "✗ Not sent: this gateway only accepts messages from senders on its "
    "list, and you're not on it. Ask its operator to add your address.")
KEY_HERE_NOW_TEXT = (
    "✗ Not sent{to}: this gateway did not have your key yet, so it could not "
    "check who you are. It has it now: please send the message again.")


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
        if verified:
            self._route_dm_notice(self._refusal_notice(msg, to, who, text, row))
        else:
            self._tell_when_proven(msg, to, who, text, row)

    def _tell_when_proven(self, msg: Any, to: str, who: str, text: str,
                          row) -> None:
        """The hash is a claim, so its owner may not have written this. After
        a restart every sender reads like that until he announces again: tell
        him only if LXMF, asked again once his key is here, says these bytes
        are his (dm_notice_router). Bridge loop only."""
        packed = getattr(msg, "lxmf_recheck", None)
        if not isinstance(packed, bytes) or not self._key_ask_allowed(
                str(getattr(msg, "source_id", None) or "")):
            return
        msg = copy.copy(msg)
        msg.content = strip_unverified_mark(msg.content)
        self._route_dm_notice(
            self._refusal_notice(msg, to, who, text, row, packed))

    def _refusal_notice(self, msg: Any, to: str, who: str, text: str,
                        row=None, packed=None) -> SimpleNamespace:
        return SimpleNamespace(content=text, metadata={
            "dm_reply_notice": {
                "contact": to, "origin": who,
                "requester": self._dm_requester(
                    msg, DirectedReply(to, "", ""))},
            "dm_notice_row": row, "lxmf_recheck": packed})

    def _limit(self, name: str, *args, **kw) -> NoticeLimit:
        return self.__dict__.setdefault(name, NoticeLimit(*args, **kw))

    def _tell_unlisted(self, msg: Any) -> None:
        """The allowlist stopped him, and LXMF showed him "delivered": say so
        (operator 2026-12-23). Only a proven sender; a gateway's copy or a
        relayed text is held by the router, never answered. Just after a
        restart a LISTED sender lands here too. Runs on the LXMF thread, so
        the notice is left for the bridge loop."""
        source = str(msg.source_id or "")
        verified = (getattr(msg, "metadata", None) or {}).get(
            "source_verified") is True
        packed = None if verified else getattr(msg, "lxmf_recheck", None)
        if not verified:
            if not isinstance(packed, bytes):
                return
            msg = copy.copy(msg)
            msg.content = strip_unverified_mark(msg.content)
        listed = not verified and source in {
            str(h).lower() for h in self.rns_ingress_posture()["identities"]}
        notice = self._refusal_notice(
            msg, "", source[:8],
            KEY_HERE_NOW_TEXT.format(to="") if listed else UNLISTED_TEXT,
            packed=packed)
        if notice_route(notice.metadata["dm_reply_notice"]["requester"])[0] \
                != "lxmf":
            return
        if packed is not None and not self._key_ask_allowed(source):
            return
        daily = self._limit("_unlisted_limit", UNLISTED_AGAIN_S,
                            per_hour=UNLISTED_PER_HOUR)
        if verified and not daily.allow(source):
            return
        if packed is not None and not listed:
            # the day is spent when he is proven, not on a claim
            notice.metadata["allow"] = lambda: daily.allow(source)
        notice.metadata["known_route_only"] = True
        self._notice_from_rx(notice)

    def _key_ask_allowed(self, source: str) -> bool:
        return self._limit("_key_limit", KEY_AGAIN_S,
                           per_hour=KEY_ASKS_PER_HOUR).allow(source)
