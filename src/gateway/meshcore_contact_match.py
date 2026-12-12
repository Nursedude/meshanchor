"""MeshCore contact resolution for an addressed DM — BIC-2 MA 1c.

The rules the operator agreed 2026-12-12 (grilling Q1–Q14, plan
``.claude/plans/bic2_ma_1c_contact_resolution_2026_12_12.md``). ONE module
for both consumers — the DM send path (:func:`resolve`) and the allowlist
capture (:func:`capture_matches`) — so the two cannot drift.

Why it exists: the old matcher took ``address in pk_hex`` — a substring
anywhere in the key, no minimum, first match wins. A short or typo'd query
could DM the wrong contact, whose radio then ACKs: a true-looking
"delivered" for a reply the addressed person never got.

- hex: a PREFIX of the pubkey, case-insensitive, >= HEX_MIN chars (Q1)
- names: NFKC + casefold + strip on both sides; emoji significant (Q2)
- one exact name wins; else name-prefix (>= NAME_PREFIX_MIN) ∪ hex-prefix;
  one distinct contact matches, several are AMBIGUOUS — refused, never a
  guess (Q3, Q9, Q10)
- capture: exact name or hex prefix only — a config entry never stores a
  contact by name prefix (Q6)

Pure: no I/O, no handler state.
"""
from __future__ import annotations

import string
import unicodedata
from typing import Any, Iterable, NamedTuple, Optional, Tuple

HEX_MIN = 6
NAME_PREFIX_MIN = 2
CANDIDATES_SHOWN = 3
ID_HEX = 8
NOTICE_NAME_MAX = 20

_HEX = frozenset(string.hexdigits.lower())


class Candidate(NamedTuple):
    name: str
    pk8: str


class Resolution(NamedTuple):
    kind: str                       # "match" | "ambiguous" | "none"
    contact: Any                    # the contact on "match", else None
    candidates: Tuple[Candidate, ...]   # sorted; () on "none"


def contact_fields(contact: Any) -> Tuple[str, str]:
    """(adv_name, lowercase pubkey hex) of a dict or object contact; a
    missing field is ``""``, never None."""
    if isinstance(contact, dict):
        pk = contact.get("public_key")
        name = contact.get("adv_name")
    else:
        pk = getattr(contact, "public_key", None)
        name = getattr(contact, "adv_name", None)
    if isinstance(pk, (bytes, bytearray)):
        pk_hex = bytes(pk).hex()
    else:
        pk_hex = "" if pk is None else str(pk).strip().lower()
    return ("" if name is None else str(name)), pk_hex


def norm_name(value: Any) -> str:
    return unicodedata.normalize("NFKC", str(value)).casefold().strip()


def hex_query(value: Any) -> Optional[str]:
    """The query as a lowercase hex prefix, or None when it is not one."""
    q = str(value).strip().lower()
    if len(q) >= HEX_MIN and all(ch in _HEX for ch in q):
        return q
    return None


def is_short_hex(value: Any) -> bool:
    """All hex but under HEX_MIN: never a key address (review r1 #2/#3) —
    the sender / the config author is TOLD the rule, never a bare miss."""
    q = str(value).strip().lower()
    return 0 < len(q) < HEX_MIN and all(ch in _HEX for ch in q)


def _identity(contact: Any, pk_hex: str) -> Any:
    return pk_hex if pk_hex else id(contact)


def _candidates(found: Iterable[Tuple[Any, str, str]]) -> Tuple[Candidate, ...]:
    return tuple(sorted(
        (Candidate(name, pk[:ID_HEX]) for _c, name, pk in found),
        key=lambda c: (norm_name(c.name), c.pk8)))


def _distinct(found):
    seen, out = set(), []
    for c, name, pk in found:
        key = _identity(c, pk)
        if key not in seen:
            seen.add(key)
            out.append((c, name, pk))
    return out


def resolve(contacts: Optional[Iterable[Any]], query: Any) -> Resolution:
    """Resolve an ``@query`` against the radio's contact list (Q3)."""
    q = norm_name(query)
    if not contacts or not q:
        return Resolution("none", None, ())
    fields = [(c, *contact_fields(c)) for c in contacts]
    exact = _distinct([f for f in fields if f[1] and norm_name(f[1]) == q])
    if len(exact) == 1:
        return Resolution("match", exact[0][0], _candidates(exact))
    if len(exact) > 1:
        return Resolution("ambiguous", None, _candidates(exact))
    hq = hex_query(query)
    pool = []
    for f in fields:
        _c, name, pk = f
        by_name = (len(q) >= NAME_PREFIX_MIN and name
                   and norm_name(name).startswith(q))
        by_hex = hq is not None and pk.startswith(hq)
        if by_name or by_hex:
            pool.append(f)
    pool = _distinct(pool)
    if len(pool) == 1:
        return Resolution("match", pool[0][0], _candidates(pool))
    if len(pool) > 1:
        return Resolution("ambiguous", None, _candidates(pool))
    return Resolution("none", None, ())


def capture_matches(contact: Any, entry: Any) -> bool:
    """Does this pending contact satisfy one allowlist entry (Q6)? Exact
    normalised name, or a pubkey prefix of >= HEX_MIN hex — never a name
    prefix."""
    e = norm_name(entry)
    if not e:
        return False
    name, pk = contact_fields(contact)
    if name and norm_name(name) == e:
        return True
    hq = hex_query(entry)
    return bool(hq and pk.startswith(hq))


def _printable(value: Any, limit: int) -> str:
    s = "".join(ch if ch.isprintable() else "?" for ch in str(value))
    return s[:limit]


def contact_label(name: Any, pk8: Any) -> str:
    """How a resolved contact is named in a mesh notice (Q11): ``"Name"
    (8hex)``. A name containing "ack" is withheld (operator 12-11); the hex
    id is never withheld — hex cannot spell "ack"."""
    from gateway.meshcore_dm_reply import NAME_WITHHELD, notice_name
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
    from gateway.meshcore_dm_reply import notice_name
    n = len(res.candidates)
    shown = ", ".join(contact_label(c.name, c.pk8)
                      for c in res.candidates[:CANDIDATES_SHOWN])
    more = f" (+{n - CANDIDATES_SHOWN} more)" if n > CANDIDATES_SHOWN else ""
    q = notice_name(_printable(query, NOTICE_NAME_MAX))
    return (f"✗ '@{q}' matches {n} MeshCore contacts — reply not sent: "
            f"{shown}{more}")
