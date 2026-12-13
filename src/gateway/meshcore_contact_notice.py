"""How a resolved / ambiguous MeshCore contact is NAMED in a mesh notice —
BIC-2 MA 1c (Q4/Q11/Q12).

Split out of ``meshcore_contact_match`` (2026-12-12, the MF resolver port):
the resolver is now byte-identical across MeshForge and MeshAnchor
(``parity_check`` BYTE_IDENTICAL), stdlib-only and app-agnostic; these
formatters depend on MeshAnchor's reply-DM notice vocabulary
(``meshcore_dm_reply.notice_name``), which MeshForge does not have.
"""
from __future__ import annotations

from typing import Any

from .meshcore_contact_match import ID_HEX, Resolution
from .meshcore_dm_reply import NAME_WITHHELD, notice_name

CANDIDATES_SHOWN = 3
NOTICE_NAME_MAX = 20


def _printable(value: Any, limit: int) -> str:
    s = "".join(ch if ch.isprintable() else "?" for ch in str(value))
    return s[:limit]


def contact_label(name: Any, pk8: Any) -> str:
    """How a resolved contact is named in a mesh notice (Q11): ``"Name"
    (8hex)``. A name containing "ack" is withheld (operator 12-11); the hex
    id is never withheld — hex cannot spell "ack"."""
    pk = _printable(pk8 or "", ID_HEX)
    nm = _printable(name or "", NOTICE_NAME_MAX)
    if not nm:
        return f"({pk})"
    shown = notice_name(nm)
    if shown == NAME_WITHHELD:
        return f"{NAME_WITHHELD} ({pk})"
    return f'"{shown}" ({pk})'


def ambiguous_notice(query: Any, res: Resolution) -> str:
    """The refusal the sender sees (Q4/Q12): count, up to CANDIDATES_SHOWN
    candidates in sorted order, and how many more."""
    n = len(res.candidates)
    shown = ", ".join(contact_label(c.name, c.pk8)
                      for c in res.candidates[:CANDIDATES_SHOWN])
    more = f" (+{n - CANDIDATES_SHOWN} more)" if n > CANDIDATES_SHOWN else ""
    q = notice_name(_printable(query, NOTICE_NAME_MAX))
    return (f"✗ '@{q}' matches {n} MeshCore contacts — reply not sent: "
            f"{shown}{more}")
